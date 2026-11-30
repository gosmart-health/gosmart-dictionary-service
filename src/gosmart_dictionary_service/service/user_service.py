"""Service for managing registrant Users, Identities, Password Credentials, Quotas, and API Keys in Neo4j."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from gosmart_dictionary_service.core.config import QUOTA_WINDOW_SECONDS, Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.core.security import (
    generate_api_key,
    generate_verification_token,
    hash_api_key,
    hash_password,
    hash_token,
    verify_password,
)
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.auth import (
    AuthenticatorNode,
    HasAuthenticatorRelation,
    HasIdentityRelation,
    IdentityNode,
    QuotaStatus,
    UserNode,
    UsesAuthenticatorRelation,
)

logger = get_logger("gosmart_ds.user_service")

UNLIMITED_TIERS = frozenset({"PAID", "INTERNAL_SERVICE", "ADMIN"})
UNLIMITED_ROLES = frozenset({"ADMIN", "PLATFORM_ADMIN"})


class EmailAlreadyRegisteredError(ValueError):
    """Raised when attempting to register an email address that is already verified."""


class EmailNotVerifiedError(PermissionError):
    """Raised when a user enters valid credentials before verifying their email address."""


class InvalidVerificationTokenError(ValueError):
    """Raised when an email verification token is invalid, already used, or expired."""


def _coerce_optional_int(val: Any) -> Optional[int]:
    """Convert a Neo4j/JSON scalar to a non-negative int, treating None or blank strings as None."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        int_val = int(val)
        return int_val if int_val >= 0 else None
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
            return parsed if parsed >= 0 else None
        except ValueError:
            return None
    return None


def epoch_to_iso_utc(epoch_sec: Optional[int]) -> Optional[str]:
    """Format UTC Unix epoch seconds as an ISO-8601 string."""
    if epoch_sec is None:
        return None
    return datetime.fromtimestamp(int(epoch_sec), tz=timezone.utc).isoformat()


def is_user_exempt_from_quota(user: Optional[Mapping[str, Any]]) -> bool:
    """Return True when ``user`` belongs to a paid, internal service, or admin tier/role."""
    if not user:
        return False
    tier = str(user.get("tier") or "PUBLIC").strip().upper()
    if tier in UNLIMITED_TIERS:
        return True
    raw_roles = user.get("system_roles") or []
    roles = {str(r).strip().upper() for r in raw_roles if r}
    return bool(roles & UNLIMITED_ROLES)


def resolve_user_quota_allowance_5h(
    user: Optional[Mapping[str, Any]],
    settings: Optional[Settings] = None,
) -> Optional[int]:
    """Return the 5-hour query refill allowance for ``user``, or ``None`` if unlimited."""
    if is_user_exempt_from_quota(user):
        return None
    cfg = settings or get_settings()
    return max(0, int(cfg.LIMIT_PER_5H))


def build_quota_status(
    user: Optional[Mapping[str, Any]],
    settings: Optional[Settings] = None,
    *,
    now_epoch: Optional[int] = None,
) -> QuotaStatus:
    """Project a user mapping into a normalized ``QuotaStatus`` (computing effective refill if expired/missing)."""
    if not user:
        return QuotaStatus()

    allowance = resolve_user_quota_allowance_5h(user, settings=settings)
    if allowance is None:
        return QuotaStatus(is_unlimited=True)

    now_ts = int(now_epoch) if now_epoch is not None else int(datetime.now(timezone.utc).timestamp())
    rem = _coerce_optional_int(user.get("limit_rate_per_5h"))
    reset_ep = _coerce_optional_int(user.get("limit_reset_epoch"))

    if rem is None or reset_ep is None or reset_ep <= now_ts:
        rem = allowance
        reset_ep = now_ts + QUOTA_WINDOW_SECONDS

    return QuotaStatus(
        is_unlimited=False,
        limit_per_5h=allowance,
        limit_rate_per_5h=max(0, rem),
        limit_reset_epoch=reset_ep,
        limit_reset_iso=epoch_to_iso_utc(reset_ep),
    )


def build_rate_limit_headers(quota: Optional[QuotaStatus]) -> Dict[str, str]:
    """Build standard ``X-RateLimit-*`` HTTP headers for a metered ``QuotaStatus``."""
    if quota is None or quota.is_unlimited:
        return {}
    return {
        "X-RateLimit-Limit": str(quota.limit_per_5h if quota.limit_per_5h is not None else 0),
        "X-RateLimit-Remaining": str(quota.limit_rate_per_5h if quota.limit_rate_per_5h is not None else 0),
        "X-RateLimit-Reset": str(quota.limit_reset_epoch if quota.limit_reset_epoch is not None else 0),
    }


class QuotaExceededError(PermissionError):
    """Raised when a free-tier user exhausts their 5-hour LLM search/chat query quota."""

    def __init__(self, quota: QuotaStatus, *, now_epoch: Optional[int] = None) -> None:
        self.quota = quota
        now_ts = int(now_epoch) if now_epoch is not None else int(datetime.now(timezone.utc).timestamp())
        reset_ep = int(quota.limit_reset_epoch or (now_ts + QUOTA_WINDOW_SECONDS))
        self.retry_after_seconds = max(1, reset_ep - now_ts)
        reset_iso = quota.limit_reset_iso or epoch_to_iso_utc(reset_ep) or ""
        limit_val = quota.limit_per_5h if quota.limit_per_5h is not None else 0
        msg = (
            f"Demonstration search quota reached ({limit_val} AI search/chat queries per 5 hours for free accounts). "
            f"Your quota will reset at {reset_iso}."
        )
        super().__init__(msg)

    def to_error_payload(self) -> Dict[str, Any]:
        """Structured HTTP 429 JSON error payload including ``limit_reset_epoch`` for local browser formatting."""
        return {
            "detail": str(self),
            "code": "quota_exceeded",
            "limit_per_5h": self.quota.limit_per_5h,
            "limit_rate_per_5h": 0,
            "limit_reset_epoch": self.quota.limit_reset_epoch,
            "limit_reset_iso": self.quota.limit_reset_iso,
            "retry_after_seconds": self.retry_after_seconds,
        }

    def to_headers(self) -> Dict[str, str]:
        """HTTP 429 response headers combining ``Retry-After`` and ``X-RateLimit-*``."""
        headers = {"Retry-After": str(self.retry_after_seconds)}
        headers.update(build_rate_limit_headers(self.quota))
        return headers


def _clean_neo4j_value(val: Any) -> Any:
    """Normalize Neo4j-specific types (e.g. neo4j.time.DateTime) to standard Python types."""
    if hasattr(val, "to_native"):
        return val.to_native()
    if isinstance(val, dict):
        return {k: _clean_neo4j_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clean_neo4j_value(v) for v in val]
    return val


def _to_iso_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _parse_utc_datetime(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val.strip():
        parsed = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


class UserService:
    """Service for managing Users, Identities, Authenticators, Quotas, and API Keys in Neo4j."""

    def __init__(
        self,
        client: Optional[Neo4jClient] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.client = client or neo4j_client
        self._settings = settings

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    async def register_user(
        self,
        *,
        email: str,
        password: str,
        display_name: Optional[str] = None,
        terms_accepted: bool = False,
        test_id: Optional[str] = None,
        acted_by: str = "self_register",
    ) -> Tuple[Dict[str, Any], str]:
        """Register a new local registrant account with ``email_verified=False``.

        Returns ``(user_dict, raw_verification_token)``. If an unverified account with the same
        email already exists, refreshes its verification token and password cleanly; if an
        already-verified account exists, raises ``EmailAlreadyRegisteredError``.
        """
        if not terms_accepted:
            raise ValueError("You must accept the terminology terms of use to register.")

        normalized_email = email.strip().lower()
        clean_display_name = (display_name or "").strip() or normalized_email.split("@")[0]

        existing = await self.get_user_by_email(normalized_email)
        if existing and existing.get("email_verified") is True:
            raise EmailAlreadyRegisteredError("An account with this email address is already registered.")

        raw_token, token_hash = generate_verification_token()
        now_utc = datetime.now(timezone.utc)
        now_epoch = int(now_utc.timestamp())
        initial_limit = max(0, int(self.settings.LIMIT_PER_5H))
        initial_reset_epoch = now_epoch + QUOTA_WINDOW_SECONDS
        expires_at = now_utc + timedelta(hours=self.settings.EMAIL_VERIFICATION_EXPIRE_HOURS)
        pwd_hash = hash_password(password)

        user_node = UserNode(
            display_name=clean_display_name,
            primary_email=normalized_email,
            is_active=True,
            is_shadow=False,
            email_verified=False,
            verification_token_hash=token_hash,
            verification_expires_at=expires_at,
            terms_accepted_at=now_utc,
            tier="PUBLIC",
            system_roles=["USER"],
            limit_rate_per_5h=initial_limit,
            limit_reset_epoch=initial_reset_epoch,
            test_id=test_id,
            ActedBy=acted_by,
        )

        identity_node = IdentityNode(
            provider="local",
            external_sub=normalized_email,
            identifier=normalized_email,
            email=normalized_email,
            email_verified=False,
            test_id=test_id,
            ActedBy=acted_by,
        )

        auth_node = AuthenticatorNode(
            authenticator_type="password",
            secret_hash=pwd_hash,
            name="Primary Password",
            test_id=test_id,
            ActedBy=acted_by,
        )

        rel_has_id = HasIdentityRelation(
            start_node_id=user_node.id,
            end_node_id=identity_node.id,
            test_id=test_id,
            ActedBy=acted_by,
        )
        rel_uses_auth = UsesAuthenticatorRelation(
            start_node_id=identity_node.id,
            end_node_id=auth_node.id,
            test_id=test_id,
            ActedBy=acted_by,
        )

        # If an unverified user already exists, soft-retire any prior password authenticators
        # before attaching the newly hashed password credential.
        if existing:
            retire_old_pwd_query = """
            MATCH (u:User {id: $user_id})-[:HAS_IDENTITY]->(i:Identity {provider: 'local'})
                  -[:USES_AUTHENTICATOR]->(old_a:Authenticator {authenticator_type: 'password'})
            WHERE old_a.id <> $new_auth_id
            SET old_a.Action = 'DELETE',
                old_a.is_revoked = true,
                old_a.UpdatedAt = datetime({timezone: 'UTC'})
            """
            await self.client.execute_query(
                retire_old_pwd_query,
                {"user_id": existing["id"], "new_auth_id": auth_node.id},
            )

        query = """
        MERGE (u:User {id: $user.id})
        ON CREATE SET u.display_name = $user.display_name,
                      u.primary_email = $user.primary_email,
                      u.is_active = true,
                      u.is_shadow = false,
                      u.email_verified = false,
                      u.verification_token_hash = $user.verification_token_hash,
                      u.verification_expires_at = datetime($user.verification_expires_at),
                      u.terms_accepted_at = datetime($user.terms_accepted_at),
                      u.tier = $user.tier,
                      u.system_roles = $user.system_roles,
                      u.limit_rate_per_5h = $user.limit_rate_per_5h,
                      u.limit_reset_epoch = $user.limit_reset_epoch,
                      u.test_id = $user.test_id,
                      u.Action = 'CREATE',
                      u.ActedAt = datetime({timezone: 'UTC'}),
                      u.ActedBy = $user.ActedBy,
                      u.CreatedAt = datetime({timezone: 'UTC'})
        ON MATCH SET  u.display_name = $user.display_name,
                      u.is_active = true,
                      u.email_verified = false,
                      u.verification_token_hash = $user.verification_token_hash,
                      u.verification_expires_at = datetime($user.verification_expires_at),
                      u.terms_accepted_at = datetime($user.terms_accepted_at),
                      u.limit_rate_per_5h = coalesce(u.limit_rate_per_5h, $user.limit_rate_per_5h),
                      u.limit_reset_epoch = coalesce(u.limit_reset_epoch, $user.limit_reset_epoch),
                      u.test_id = coalesce($user.test_id, u.test_id),
                      u.Action = 'UPDATE',
                      u.ActedAt = datetime({timezone: 'UTC'}),
                      u.ActedBy = $user.ActedBy,
                      u.UpdatedAt = datetime({timezone: 'UTC'})

        MERGE (i:Identity {id: $identity.id})
        ON CREATE SET i.provider = $identity.provider,
                      i.external_sub = $identity.external_sub,
                      i.identifier = $identity.identifier,
                      i.email = $identity.email,
                      i.email_verified = false,
                      i.test_id = $identity.test_id,
                      i.Action = 'CREATE',
                      i.ActedAt = datetime({timezone: 'UTC'}),
                      i.ActedBy = $identity.ActedBy,
                      i.CreatedAt = datetime({timezone: 'UTC'})
        ON MATCH SET  i.email_verified = false,
                      i.test_id = coalesce($identity.test_id, i.test_id),
                      i.Action = 'UPDATE',
                      i.ActedAt = datetime({timezone: 'UTC'}),
                      i.ActedBy = $identity.ActedBy,
                      i.UpdatedAt = datetime({timezone: 'UTC'})

        MERGE (a:Authenticator {id: $auth.id})
        ON CREATE SET a.authenticator_type = $auth.authenticator_type,
                      a.secret_hash = $auth.secret_hash,
                      a.name = $auth.name,
                      a.scopes = $auth.scopes,
                      a.is_revoked = false,
                      a.test_id = $auth.test_id,
                      a.Action = 'CREATE',
                      a.ActedAt = datetime({timezone: 'UTC'}),
                      a.ActedBy = $auth.ActedBy,
                      a.CreatedAt = datetime({timezone: 'UTC'})
        ON MATCH SET  a.secret_hash = $auth.secret_hash,
                      a.is_revoked = false,
                      a.Action = 'UPDATE',
                      a.ActedAt = datetime({timezone: 'UTC'}),
                      a.ActedBy = $auth.ActedBy,
                      a.UpdatedAt = datetime({timezone: 'UTC'})

        MERGE (u)-[r_hi:HAS_IDENTITY {id: $rel_hi.id}]->(i)
        ON CREATE SET r_hi.test_id = $rel_hi.test_id,
                      r_hi.Action = 'CREATE',
                      r_hi.ActedAt = datetime({timezone: 'UTC'}),
                      r_hi.ActedBy = $rel_hi.ActedBy,
                      r_hi.CreatedAt = datetime({timezone: 'UTC'})

        MERGE (i)-[r_ua:USES_AUTHENTICATOR {id: $rel_ua.id}]->(a)
        ON CREATE SET r_ua.test_id = $rel_ua.test_id,
                      r_ua.Action = 'CREATE',
                      r_ua.ActedAt = datetime({timezone: 'UTC'}),
                      r_ua.ActedBy = $rel_ua.ActedBy,
                      r_ua.CreatedAt = datetime({timezone: 'UTC'})

        RETURN properties(u) AS user
        """
        params = {
            "user": {
                "id": user_node.id,
                "display_name": user_node.display_name,
                "primary_email": user_node.primary_email,
                "verification_token_hash": token_hash,
                "verification_expires_at": expires_at.isoformat(),
                "terms_accepted_at": now_utc.isoformat(),
                "tier": user_node.tier,
                "system_roles": user_node.system_roles,
                "limit_rate_per_5h": user_node.limit_rate_per_5h,
                "limit_reset_epoch": user_node.limit_reset_epoch,
                "test_id": user_node.test_id,
                "ActedBy": user_node.ActedBy,
            },
            "identity": {
                "id": identity_node.id,
                "provider": identity_node.provider,
                "external_sub": identity_node.external_sub,
                "identifier": identity_node.identifier,
                "email": identity_node.email,
                "test_id": identity_node.test_id,
                "ActedBy": identity_node.ActedBy,
            },
            "auth": {
                "id": auth_node.id,
                "authenticator_type": auth_node.authenticator_type,
                "secret_hash": auth_node.secret_hash,
                "name": auth_node.name,
                "scopes": auth_node.scopes,
                "test_id": auth_node.test_id,
                "ActedBy": auth_node.ActedBy,
            },
            "rel_hi": {
                "id": rel_has_id.id,
                "test_id": rel_has_id.test_id,
                "ActedBy": rel_has_id.ActedBy,
            },
            "rel_ua": {
                "id": rel_uses_auth.id,
                "test_id": rel_uses_auth.test_id,
                "ActedBy": rel_uses_auth.ActedBy,
            },
        }
        records = await self.client.execute_query(query, params)
        user_data = _clean_neo4j_value(records[0].get("user", records[0])) if records else user_node.model_dump()
        logger.info("user_registered_pending_verification", user_id=user_data.get("id"), email=normalized_email)
        return user_data, raw_token

    async def ensure_user_quota_refilled(
        self,
        user: Dict[str, Any],
        *,
        now_epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Ensure ``limit_rate_per_5h`` and ``limit_reset_epoch`` are initialized and refilled if expired.

        Does NOT decrement the quota. Executes a Neo4j write ONLY when a free-tier user has missing/empty
        quota fields or an expired 5-hour window; during an active window, zero DB queries are issued.
        """
        if not user or not user.get("id"):
            return user

        allowance = resolve_user_quota_allowance_5h(user, settings=self.settings)
        if allowance is None:
            return user

        now_ts = int(now_epoch) if now_epoch is not None else int(datetime.now(timezone.utc).timestamp())
        rem = _coerce_optional_int(user.get("limit_rate_per_5h"))
        reset_ep = _coerce_optional_int(user.get("limit_reset_epoch"))

        if rem is not None and reset_ep is not None and reset_ep > now_ts:
            user["limit_rate_per_5h"] = rem
            user["limit_reset_epoch"] = reset_ep
            return user

        next_reset = now_ts + QUOTA_WINDOW_SECONDS
        refill_query = """
        MATCH (u:User {id: $user_id})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
        WITH u,
             (
                 u.limit_rate_per_5h IS NULL
                 OR toString(u.limit_rate_per_5h) = ''
                 OR u.limit_reset_epoch IS NULL
                 OR toString(u.limit_reset_epoch) = ''
                 OR toInteger(u.limit_reset_epoch) <= $now_epoch
             ) AS needs_refill
        FOREACH (_ IN CASE WHEN needs_refill THEN [1] ELSE [] END |
            SET u.limit_rate_per_5h = $allowance,
                u.limit_reset_epoch = $next_reset_epoch,
                u.UpdatedAt = datetime({timezone: 'UTC'})
        )
        RETURN u.limit_rate_per_5h AS limit_rate_per_5h,
               u.limit_reset_epoch AS limit_reset_epoch
        """
        records = await self.client.execute_query(
            refill_query,
            {
                "user_id": str(user["id"]),
                "now_epoch": now_ts,
                "allowance": allowance,
                "next_reset_epoch": next_reset,
            },
        )
        if records:
            row = _clean_neo4j_value(records[0])
            user["limit_rate_per_5h"] = _coerce_optional_int(row.get("limit_rate_per_5h"))
            user["limit_reset_epoch"] = _coerce_optional_int(row.get("limit_reset_epoch"))
        else:
            user["limit_rate_per_5h"] = allowance
            user["limit_reset_epoch"] = next_reset
        return user

    async def consume_search_quota(
        self,
        user: Dict[str, Any],
        *,
        now_epoch: Optional[int] = None,
    ) -> QuotaStatus:
        """Atomically refill (if null/expired) and consume 1 query from ``user``'s 5-hour search/chat quota.

        Raises ``QuotaExceededError`` before any LLM/embedding work when a free-tier user has 0 queries left.
        """
        if not user or not user.get("id"):
            return QuotaStatus()

        if is_user_exempt_from_quota(user):
            return QuotaStatus(is_unlimited=True)

        now_ts = int(now_epoch) if now_epoch is not None else int(datetime.now(timezone.utc).timestamp())
        allowance = max(0, int(self.settings.LIMIT_PER_5H))
        next_reset = now_ts + QUOTA_WINDOW_SECONDS

        consume_query = """
        MATCH (u:User {id: $user_id})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
          AND u.is_active = true
        WITH u,
             (
                 toUpper(coalesce(u.tier, 'PUBLIC')) IN ['PAID', 'INTERNAL_SERVICE', 'ADMIN']
                 OR any(r IN coalesce(u.system_roles, []) WHERE toUpper(toString(r)) IN ['ADMIN', 'PLATFORM_ADMIN'])
             ) AS is_exempt,
             (
                 u.limit_rate_per_5h IS NULL
                 OR toString(u.limit_rate_per_5h) = ''
                 OR u.limit_reset_epoch IS NULL
                 OR toString(u.limit_reset_epoch) = ''
                 OR toInteger(u.limit_reset_epoch) <= $now_epoch
             ) AS needs_refill
        WITH u, is_exempt,
             CASE
               WHEN is_exempt THEN null
               WHEN needs_refill THEN $allowance
               ELSE toInteger(u.limit_rate_per_5h)
             END AS effective_remaining,
             CASE
               WHEN is_exempt THEN null
               WHEN needs_refill THEN $next_reset_epoch
               ELSE toInteger(u.limit_reset_epoch)
             END AS effective_reset_epoch
        WITH u, is_exempt, effective_remaining, effective_reset_epoch,
             CASE
               WHEN is_exempt THEN true
               ELSE effective_remaining > 0
             END AS allowed,
             CASE
               WHEN is_exempt THEN null
               WHEN effective_remaining > 0 THEN effective_remaining - 1
               ELSE 0
             END AS new_remaining
        FOREACH (_ IN CASE WHEN NOT is_exempt THEN [1] ELSE [] END |
            SET u.limit_rate_per_5h = new_remaining,
                u.limit_reset_epoch = effective_reset_epoch,
                u.UpdatedAt = datetime({timezone: 'UTC'})
        )
        RETURN is_exempt,
               allowed,
               new_remaining AS limit_rate_per_5h,
               effective_reset_epoch AS limit_reset_epoch,
               u.tier AS tier,
               u.system_roles AS system_roles
        """
        records = await self.client.execute_query(
            consume_query,
            {
                "user_id": str(user["id"]),
                "now_epoch": now_ts,
                "allowance": allowance,
                "next_reset_epoch": next_reset,
            },
        )
        if not records:
            raise PermissionError("Authenticated user account is inactive or no longer exists.")

        row = _clean_neo4j_value(records[0])
        if row.get("tier"):
            user["tier"] = row["tier"]
        if row.get("system_roles") is not None:
            user["system_roles"] = list(row["system_roles"])

        if bool(row.get("is_exempt")):
            return QuotaStatus(is_unlimited=True)

        remaining = _coerce_optional_int(row.get("limit_rate_per_5h"))
        reset_ep = _coerce_optional_int(row.get("limit_reset_epoch")) or next_reset
        final_remaining = remaining if remaining is not None else 0

        user["limit_rate_per_5h"] = final_remaining
        user["limit_reset_epoch"] = reset_ep

        quota = QuotaStatus(
            is_unlimited=False,
            limit_per_5h=allowance,
            limit_rate_per_5h=final_remaining,
            limit_reset_epoch=reset_ep,
            limit_reset_iso=epoch_to_iso_utc(reset_ep),
        )
        if not bool(row.get("allowed")):
            logger.info(
                "user_search_quota_exceeded",
                user_id=user.get("id"),
                limit_per_5h=allowance,
                limit_reset_epoch=reset_ep,
            )
            raise QuotaExceededError(quota, now_epoch=now_ts)

        return quota

    async def verify_email_token(
        self,
        raw_token: str,
        *,
        acted_by: str = "email_verification",
    ) -> Dict[str, Any]:
        """Confirm an email verification token and activate the registrant account."""
        cleaned_token = (raw_token or "").strip()
        if not cleaned_token:
            raise InvalidVerificationTokenError("Verification token is required.")

        token_hash = hash_token(cleaned_token)
        lookup_query = """
        MATCH (u:User {verification_token_hash: $token_hash})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
          AND u.is_active = true
        RETURN properties(u) AS user
        LIMIT 1
        """
        records = await self.client.execute_query(lookup_query, {"token_hash": token_hash})
        if not records:
            raise InvalidVerificationTokenError("Verification link is invalid or has already been used.")

        user_data = _clean_neo4j_value(records[0].get("user", records[0]))
        expires_at = _parse_utc_datetime(user_data.get("verification_expires_at"))
        if expires_at is not None and expires_at <= datetime.now(timezone.utc):
            raise InvalidVerificationTokenError("Verification link has expired. Please register again to resend.")

        activate_query = """
        MATCH (u:User {id: $user_id})
        SET u.email_verified = true,
            u.verification_token_hash = null,
            u.verification_expires_at = null,
            u.Action = 'UPDATE',
            u.ActedAt = datetime({timezone: 'UTC'}),
            u.ActedBy = $acted_by,
            u.UpdatedAt = datetime({timezone: 'UTC'})
        WITH u
        OPTIONAL MATCH (u)-[:HAS_IDENTITY]->(i:Identity {provider: 'local'})
        SET i.email_verified = true,
            i.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN properties(u) AS user
        """
        updated_records = await self.client.execute_query(
            activate_query,
            {"user_id": user_data["id"], "acted_by": acted_by},
        )
        verified_user = (
            _clean_neo4j_value(updated_records[0].get("user", updated_records[0])) if updated_records else user_data
        )
        verified_user["email_verified"] = True
        logger.info("user_email_verified", user_id=verified_user.get("id"), email=verified_user.get("primary_email"))
        return verified_user

    async def authenticate_local(
        self,
        identifier: str,
        password: str,
        *,
        require_verified: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Authenticate user by local email or username and password.

        Returns ``None`` on invalid credentials, or raises ``EmailNotVerifiedError`` when the
        password matches an account whose email address has not been verified yet.
        """
        norm_identifier = identifier.strip()
        norm_email = identifier.strip().lower()

        query = """
        MATCH (u:User)-[:HAS_IDENTITY]->(i:Identity {provider: 'local'})
              -[:USES_AUTHENTICATOR]->(a:Authenticator {authenticator_type: 'password'})
        WHERE (i.identifier = $identifier OR toLower(u.primary_email) = $email)
          AND u.is_active = true
          AND (u.Action IS NULL OR u.Action <> 'DELETE')
          AND (a.Action IS NULL OR a.Action <> 'DELETE')
          AND coalesce(a.is_revoked, false) = false
        RETURN properties(u) AS user, properties(a) AS authenticator, a.id AS auth_id
        ORDER BY a.CreatedAt DESC
        LIMIT 1
        """
        records = await self.client.execute_query(query, {"identifier": norm_identifier, "email": norm_email})
        if not records:
            return None

        record = records[0]
        user_data = _clean_neo4j_value(record.get("user"))
        auth_data = _clean_neo4j_value(record.get("authenticator"))

        if not user_data or not auth_data or not auth_data.get("secret_hash"):
            return None

        if not verify_password(password, auth_data["secret_hash"]):
            return None

        if require_verified and user_data.get("email_verified") is False:
            raise EmailNotVerifiedError("Please verify your email address before logging in.")

        auth_id = record.get("auth_id") or auth_data.get("id")
        if auth_id:
            update_query = """
            MATCH (a:Authenticator {id: $auth_id})
            SET a.last_used_at = datetime({timezone: 'UTC'})
            """
            await self.client.execute_query(update_query, {"auth_id": auth_id})

        user_data = await self.ensure_user_quota_refilled(user_data)
        return user_data

    async def create_api_key(
        self,
        user_id: str,
        name: str,
        scopes: Optional[List[str]] = None,
        expires_at: Optional[datetime] = None,
        test_id: Optional[str] = None,
        acted_by: str = "system",
    ) -> Dict[str, Any]:
        """Generate and attach a secure API Key Authenticator directly to a User."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("API key name cannot be empty.")

        raw_key, visible_prefix, key_hash = generate_api_key()
        scopes_list = scopes or ["*"]

        auth_node = AuthenticatorNode(
            authenticator_type="api_key",
            secret_hash=key_hash,
            prefix=visible_prefix,
            name=clean_name,
            scopes=scopes_list,
            expires_at=expires_at,
            is_revoked=False,
            test_id=test_id,
            ActedBy=acted_by,
        )

        rel = HasAuthenticatorRelation(
            start_node_id=user_id,
            end_node_id=auth_node.id,
            test_id=test_id,
            ActedBy=acted_by,
        )

        query = """
        MATCH (u:User {id: $user_id})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
        MERGE (a:Authenticator {id: $auth.id})
        ON CREATE SET a.authenticator_type = 'api_key',
                      a.secret_hash = $auth.secret_hash,
                      a.prefix = $auth.prefix,
                      a.name = $auth.name,
                      a.scopes = $auth.scopes,
                      a.expires_at = $auth.expires_at,
                      a.is_revoked = false,
                      a.test_id = $auth.test_id,
                      a.Action = 'CREATE',
                      a.ActedAt = datetime({timezone: 'UTC'}),
                      a.ActedBy = $acted_by,
                      a.CreatedAt = datetime({timezone: 'UTC'})

        MERGE (u)-[r:HAS_AUTHENTICATOR {id: $rel_id}]->(a)
        ON CREATE SET r.test_id = $rel_test_id,
                      r.Action = 'CREATE',
                      r.ActedAt = datetime({timezone: 'UTC'}),
                      r.ActedBy = $acted_by,
                      r.CreatedAt = datetime({timezone: 'UTC'})

        RETURN properties(a) AS authenticator
        """
        params = {
            "user_id": user_id,
            "auth": {
                "id": auth_node.id,
                "secret_hash": auth_node.secret_hash,
                "prefix": auth_node.prefix,
                "name": auth_node.name,
                "scopes": auth_node.scopes,
                "expires_at": auth_node.expires_at.isoformat() if auth_node.expires_at else None,
                "test_id": test_id,
            },
            "rel_id": rel.id,
            "rel_test_id": test_id,
            "acted_by": acted_by,
        }
        records = await self.client.execute_query(query, params)
        created_props = _clean_neo4j_value(records[0].get("authenticator", {})) if records else {}
        created_at = _to_iso_str(created_props.get("CreatedAt")) or datetime.now(timezone.utc).isoformat()

        return {
            "id": auth_node.id,
            "authenticator_id": auth_node.id,
            "raw_api_key": raw_key,
            "prefix": visible_prefix,
            "name": clean_name,
            "scopes": scopes_list,
            "created_at": created_at,
            "last_used_at": None,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "is_revoked": False,
        }

    async def list_api_keys(
        self,
        user_id: str,
        *,
        include_revoked: bool = False,
    ) -> List[Dict[str, Any]]:
        """List non-secret API key metadata owned by ``user_id``."""
        query = """
        MATCH (u:User {id: $user_id})-[:HAS_AUTHENTICATOR]->(a:Authenticator {authenticator_type: 'api_key'})
        WHERE (
            $include_revoked = true
            OR ((a.Action IS NULL OR a.Action <> 'DELETE') AND coalesce(a.is_revoked, false) = false)
        )
        RETURN properties(a) AS authenticator
        ORDER BY a.CreatedAt DESC
        """
        records = await self.client.execute_query(
            query,
            {"user_id": user_id, "include_revoked": include_revoked},
        )
        items: List[Dict[str, Any]] = []
        for rec in records:
            props = _clean_neo4j_value(rec.get("authenticator", rec))
            is_revoked = bool(props.get("is_revoked")) or props.get("Action") == "DELETE"
            items.append(
                {
                    "id": props.get("id", ""),
                    "name": props.get("name") or "API Key",
                    "prefix": props.get("prefix") or self.settings.API_KEY_PREFIX,
                    "scopes": list(props.get("scopes") or ["*"]),
                    "created_at": _to_iso_str(props.get("CreatedAt")),
                    "last_used_at": _to_iso_str(props.get("last_used_at")),
                    "expires_at": _to_iso_str(props.get("expires_at")),
                    "is_revoked": is_revoked,
                }
            )
        return items

    async def revoke_api_key(
        self,
        user_id: str,
        key_id: str,
        *,
        acted_by: str = "user",
    ) -> bool:
        """Non-destructively revoke an API key belonging to ``user_id``."""
        query = """
        MATCH (u:User {id: $user_id})-[:HAS_AUTHENTICATOR]->(
            a:Authenticator {id: $key_id, authenticator_type: 'api_key'}
        )
        WHERE (a.Action IS NULL OR a.Action <> 'DELETE')
          AND coalesce(a.is_revoked, false) = false
        SET a.is_revoked = true,
            a.Action = 'DELETE',
            a.ActedAt = datetime({timezone: 'UTC'}),
            a.ActedBy = $acted_by,
            a.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN a.id AS id
        """
        records = await self.client.execute_query(
            query,
            {"user_id": user_id, "key_id": key_id, "acted_by": acted_by},
        )
        revoked = bool(records)
        if revoked:
            logger.info("api_key_revoked", user_id=user_id, key_id=key_id, acted_by=acted_by)
        return revoked

    async def authenticate_api_key(self, raw_api_key: str) -> Optional[Dict[str, Any]]:
        """Authenticate a user by incoming ``X-API-Key`` header value."""
        cleaned_key = (raw_api_key or "").strip()
        if not cleaned_key:
            return None

        key_hash = hash_api_key(cleaned_key)
        query = """
        MATCH (u:User)-[:HAS_AUTHENTICATOR]->(a:Authenticator {authenticator_type: 'api_key', secret_hash: $key_hash})
        WHERE u.is_active = true
          AND coalesce(u.email_verified, true) = true
          AND (u.Action IS NULL OR u.Action <> 'DELETE')
          AND (a.Action IS NULL OR a.Action <> 'DELETE')
          AND coalesce(a.is_revoked, false) = false
          AND (a.expires_at IS NULL OR datetime(a.expires_at) > datetime({timezone: 'UTC'}))
        SET a.last_used_at = datetime({timezone: 'UTC'})
        RETURN properties(u) AS user, properties(a) AS authenticator
        LIMIT 1
        """
        records = await self.client.execute_query(query, {"key_hash": key_hash})
        if not records:
            return None

        record = records[0]
        user_data = _clean_neo4j_value(record.get("user"))
        auth_data = _clean_neo4j_value(record.get("authenticator"))
        if not user_data:
            return None

        user_data = await self.ensure_user_quota_refilled(user_data)
        user_data["api_key_scopes"] = (auth_data or {}).get("scopes", ["*"])
        user_data["api_key_name"] = (auth_data or {}).get("name")
        user_data["api_key_id"] = (auth_data or {}).get("id")
        return user_data

    async def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Fetch an active user by deterministic ID."""
        query = """
        MATCH (u:User {id: $user_id})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
        RETURN properties(u) AS user
        LIMIT 1
        """
        records = await self.client.execute_query(query, {"user_id": user_id})
        if records:
            return _clean_neo4j_value(records[0].get("user", records[0]))
        return None

    async def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Fetch an active user by normalized primary email."""
        norm_email = email.strip().lower()
        query = """
        MATCH (u:User {primary_email: $email})
        WHERE (u.Action IS NULL OR u.Action <> 'DELETE')
        RETURN properties(u) AS user
        LIMIT 1
        """
        records = await self.client.execute_query(query, {"email": norm_email})
        if records:
            return _clean_neo4j_value(records[0].get("user", records[0]))
        return None


async def ensure_quota_refilled_for_service(
    svc: Any,
    user: Dict[str, Any],
    *,
    now_epoch: Optional[int] = None,
) -> Dict[str, Any]:
    """Invoke ``svc.ensure_user_quota_refilled`` when available, falling back to in-memory calculation."""
    refill_fn: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = getattr(svc, "ensure_user_quota_refilled", None)
    if callable(refill_fn):
        return await refill_fn(user, now_epoch=now_epoch)

    status_obj = build_quota_status(user, now_epoch=now_epoch)
    if not status_obj.is_unlimited and status_obj.limit_rate_per_5h is not None:
        user["limit_rate_per_5h"] = status_obj.limit_rate_per_5h
        user["limit_reset_epoch"] = status_obj.limit_reset_epoch
    return user


async def consume_quota_for_service(
    svc: Any,
    user: Dict[str, Any],
    *,
    now_epoch: Optional[int] = None,
) -> QuotaStatus:
    """Invoke ``svc.consume_search_quota`` when available, falling back to in-memory evaluation."""
    consume_fn: Optional[Callable[..., Awaitable[QuotaStatus]]] = getattr(svc, "consume_search_quota", None)
    if callable(consume_fn):
        return await consume_fn(user, now_epoch=now_epoch)

    if is_user_exempt_from_quota(user):
        return QuotaStatus(is_unlimited=True)

    now_ts = int(now_epoch) if now_epoch is not None else int(datetime.now(timezone.utc).timestamp())
    status_obj = build_quota_status(user, now_epoch=now_ts)
    rem = status_obj.limit_rate_per_5h or 0
    reset_ep = status_obj.limit_reset_epoch or (now_ts + QUOTA_WINDOW_SECONDS)
    if rem <= 0:
        user["limit_rate_per_5h"] = 0
        user["limit_reset_epoch"] = reset_ep
        raise QuotaExceededError(
            status_obj.model_copy(update={"limit_rate_per_5h": 0, "limit_reset_epoch": reset_ep}),
            now_epoch=now_ts,
        )
    new_rem = rem - 1
    user["limit_rate_per_5h"] = new_rem
    user["limit_reset_epoch"] = reset_ep
    return status_obj.model_copy(update={"limit_rate_per_5h": new_rem, "limit_reset_epoch": reset_ep})


user_service = UserService()

__all__ = [
    "UNLIMITED_ROLES",
    "UNLIMITED_TIERS",
    "EmailAlreadyRegisteredError",
    "EmailNotVerifiedError",
    "InvalidVerificationTokenError",
    "QuotaExceededError",
    "UserService",
    "build_quota_status",
    "build_rate_limit_headers",
    "consume_quota_for_service",
    "ensure_quota_refilled_for_service",
    "epoch_to_iso_utc",
    "is_user_exempt_from_quota",
    "resolve_user_quota_allowance_5h",
    "user_service",
]
