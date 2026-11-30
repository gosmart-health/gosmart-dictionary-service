# Implementation Plan: 5-Hour Per-User LLM Search & Chat Quota (`GOSMART_DS_LIMIT_PER_5H`)

## Goal

Protect demonstration LLM and embedding API capacity by enforcing a configurable 5-hour query quota (`GOSMART_DS_LIMIT_PER_5H`, default `100`) on free-tier (`PUBLIC`) users across LLM-invoking search and AI chat entrypoints, while providing clear UI/API feedback on usage expectations, remaining queries, and exact quota reset time in the user's local browser timezone.

---

##Confirmed Design Decisions

1. **Quota Fields on `:User` (`UserNode`):**
   - `limit_rate_per_5h: Optional[int]` — Remaining LLM search/chat query balance in the active 5-hour window (initialized/refilled to `GOSMART_DS_LIMIT_PER_5H` and decremented by `1` per metered user query down to `0`).
   - `limit_reset_epoch: Optional[int]` — UTC Unix epoch timestamp (in seconds) when the active 5-hour (`18,000s`) window expires and refills.
   - Missing/`null` values on either field (including pre-existing `:User` nodes in Neo4j) or `now_epoch >= limit_reset_epoch` trigger an automatic reset and full refill.
2. **Free vs. Paid / Exempt Users:**
   - Users with `tier == "PUBLIC"` (and without `ADMIN` or `PLATFORM_ADMIN` in `system_roles`) are subject to the 5-hour quota (`GOSMART_DS_LIMIT_PER_5H`).
   - Users with `tier` in `{"PAID", "INTERNAL_SERVICE", "ADMIN"}` or role in `{"ADMIN", "PLATFORM_ADMIN"}` are currently exempt (`is_unlimited = True`), with tier-allowance resolution isolated in a helper so tier-specific paid quotas can be plugged in cleanly later.
   - Local CLI `stdio` MCP invocations (where no remote `User` principal is bound) remain unmetered local operator calls.
3. **Per-User-Query Metering Scope (1 Unit per User Query):**
   - **Metered (`-1` query):**
     - `POST /api/v1/chat` (REST & JS web chat)
     - `POST /chat` (non-JS HTML form fallback for AI chat)
     - `GET /explore?q=...` (when `q` is non-empty and not an exact `id`/`code` lookup)
     - Remote HTTP/SSE MCP tools `search_dictionary` and `ask_dictionary_ai`
   - **Unmetered (`0` queries — refill check only):**
     - Auth & API key lifecycle (`/login`, `/register`, `/verify-email`, `/keys`, `/api/v1/auth/*`)
     - Deterministic Neo4j Cypher lookups & ontology traversal (`GET /explore` without `q`, `GET /explore?id=...` / `?code=...` entity drill-downs, MCP `inspect_entity`, `lookup_concept`, `lookup_dicom`, `find_related_concepts`, `expand_descendants`, `crosswalk_codes`, `check_subsumption`, `manage_mcp_session`, `dictionary_health_check`, `*_llm_configuration`)

---

## Proposed Code Changes

### 1. Configuration ([`src/gosmart_dictionary_service/core/config.py`](./src/gosmart_dictionary_service/core/config.py) & [`.env.example`](./.env.example))

- Add `LIMIT_PER_5H: int = Field(default=100, ge=0, description="Default 5-hour LLM search/chat query quota for free-tier (PUBLIC) users")` to `Settings` (maps to `GOSMART_DS_LIMIT_PER_5H=100`).
- Define `QUOTA_WINDOW_SECONDS = 5 * 3600` (`18_000` seconds).
- Document `GOSMART_DS_LIMIT_PER_5H=100` in `.env.example`.

### 2. Models & Wire Schemas ([`src/gosmart_dictionary_service/model/auth.py`](./src/gosmart_dictionary_service/model/auth.py) & [`src/gosmart_dictionary_service/service/chat_service.py`](./src/gosmart_dictionary_service/service/chat_service.py))

- Update `UserNode` (subclass of `AuditableNode`):
  - Expand `tier` documentation to `PUBLIC | PAID | INTERNAL_SERVICE | ADMIN`.
  - Add `limit_rate_per_5h: Optional[int] = Field(default=None, ge=0, ...)`
  - Add `limit_reset_epoch: Optional[int] = Field(default=None, ge=0, ...)`
- Add `QuotaStatus` Pydantic schema in `model/auth.py`:
  - `is_unlimited: bool = False`
  - `limit_per_5h: Optional[int] = None`
  - `limit_rate_per_5h: Optional[int] = None`
  - `limit_reset_epoch: Optional[int] = None`
  - `limit_reset_iso: Optional[str] = None`
- Extend `UserProfileResponse` (`POST /api/v1/auth/login` & `GET /api/v1/auth/me`) with `limit_rate_per_5h`, `limit_reset_epoch`, and `quota: Optional[QuotaStatus]`.
- Extend `ChatResponse` with `quota: Optional[QuotaStatus] = None` so the web chat UI updates the remaining query counter immediately after each turn.

### 3. Atomic Quota Refill & Consumption ([`src/gosmart_dictionary_service/service/user_service.py`](./src/gosmart_dictionary_service/service/user_service.py) & [`src/gosmart_dictionary_service/core/auth_dependency.py`](./src/gosmart_dictionary_service/core/auth_dependency.py))

- Add `QuotaExceededError(PermissionError)` carrying `quota: QuotaStatus` and `retry_after_seconds: int`.
- Add tier policy helpers on `UserService`:
  - `resolve_tier_allowance_5h(user) -> Optional[int]`: returns `None` for `PAID` / `INTERNAL_SERVICE` / `ADMIN` tiers or `ADMIN` / `PLATFORM_ADMIN` system roles; returns `settings.LIMIT_PER_5H` for `PUBLIC`.
  - `build_quota_status(user) -> QuotaStatus`.
- **Refill on Registration, Login & Authenticated Requests (`ensure_user_quota_refilled`):**
  - On `register_user(...)`: initialize `u.limit_rate_per_5h = settings.LIMIT_PER_5H` and `u.limit_reset_epoch = now_epoch + 18000` on `:User` creation.
  - On `authenticate_local(...)` (login) and lazy request authentication (`get_current_user` / `MCPAuthMiddleware`): when `resolve_tier_allowance_5h(user) is not None` and (`limit_rate_per_5h is None` or `limit_reset_epoch is None` or `limit_reset_epoch <= now_epoch`), execute an idempotent Neo4j refill `SET u.limit_rate_per_5h = $allowance, u.limit_reset_epoch = $next_reset_epoch, u.UpdatedAt = datetime({timezone: 'UTC'})` without decrementing. During an active non-expired window, zero extra Neo4j queries are executed.
- **Atomic Refill + Decrement on Metered Search/Chat (`consume_search_quota`):**
  - For exempt users (`resolve_tier_allowance_5h(user) is None`), return `QuotaStatus(is_unlimited=True)` with zero DB writes.
  - For metered `PUBLIC` users, execute a **single atomic Neo4j Cypher write** matching `(u:User {id: $user_id})` that:
    1. Evaluates live `u.tier` / `u.system_roles` on the node (so cached MCP sessions immediately respect tier upgrades),
    2. Computes `effective_remaining` and `effective_reset_epoch` (resetting to `$allowance` and `$now_epoch + 18000` if either field is `NULL` or `u.limit_reset_epoch <= $now_epoch`),
    3. Checks `allowed = (effective_remaining > 0)` and sets `u.limit_rate_per_5h = CASE WHEN effective_remaining > 0 THEN effective_remaining - 1 ELSE 0 END` and `u.limit_reset_epoch = effective_reset_epoch`,
    4. Returns `allowed`, `limit_rate_per_5h`, and `limit_reset_epoch`.
  - If `allowed` is `False`, raise `QuotaExceededError` **before** invoking NLU LLM synthesis, vector embeddings, or Genkit chat inference.

### 4. REST API, Web Portal & MCP Enforcement

1. **REST Chat Endpoint ([`src/gosmart_dictionary_service/api/v1/endpoints/chat.py`](./src/gosmart_dictionary_service/api/v1/endpoints/chat.py)):**
   - Call `quota = await user_service.consume_search_quota(current_user)` prior to `chat_service.chat(payload)`.
   - Attach `quota` to `ChatResponse` and set `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` response headers when metered.
   - Catch `QuotaExceededError` and return HTTP `429 Too Many Requests` (`JSONResponse`) with `Retry-After` + `X-RateLimit-*` headers and body:
     ```json
     {
       "detail": "Demonstration search limit reached (100 queries per 5 hours). Quota resets at 2026-11-30T21:48:24+00:00.",
       "code": "quota_exceeded",
       "limit_per_5h": 100,
       "limit_rate_per_5h": 0,
       "limit_reset_epoch": 1796075304,
       "limit_reset_iso": "2026-11-30T21:48:24+00:00",
       "retry_after_seconds": 18000
     }
     ```
2. **Web Portal Routes ([`src/gosmart_dictionary_service/web/router.py`](./src/gosmart_dictionary_service/web/router.py)):**
   - Inject `user_quota` (`QuotaStatus`) into `_render(...)` template context for all authenticated pages.
   - Gate `POST /chat` (HTML fallback) and `GET /explore?q=...` (only when `has_search` and `not has_lookup`) with `await user_service.consume_search_quota(current_user)`, updating `current_user` in place so rendered badges show the post-query count.
   - On `QuotaExceededError`, return HTTP `429` with `Retry-After` header and `quota_exceeded` context (`limit_per_5h`, `limit_reset_epoch`, `limit_reset_iso`) without calling `chat_service` or `search_service`.
3. **MCP Tools ([`src/gosmart_dictionary_service/service/mcp_service.py`](./src/gosmart_dictionary_service/service/mcp_service.py)):**
   - In `search_dictionary` and `ask_dictionary_ai`, when `_current_mcp_user.get()` is set, call `await user_service.consume_search_quota(mcp_user)` prior to search/chat execution and include compact `quota` metadata in the tool payload.
   - Surface current user quota status in `manage_mcp_session(action="status")` when authenticated over HTTP/SSE.

### 5. Frontend Feedback, Local Browser Reset Time & Remaining Query Counter

- **Navbar Remaining Counter ([`src/gosmart_dictionary_service/web/templates/base.html`](./src/gosmart_dictionary_service/web/templates/base.html)):**
  - Add `#nav-quota-badge` next to the signed-in user showing `{{ user_quota.limit_rate_per_5h }} / {{ user_quota.limit_per_5h }} queries left` (with normal / amber low-quota / red exhausted styling, or `Unlimited` for paid/admin tiers).
- **Expectation & Reset Strip + Exhausted Alert ([`chat.html`](./src/gosmart_dictionary_service/web/templates/chat.html), [`explore.html`](./src/gosmart_dictionary_service/web/templates/explore.html), [`keys.html`](./src/gosmart_dictionary_service/web/templates/keys.html), [`style.css`](./src/gosmart_dictionary_service/web/static/style.css)):**
  - Display a concise usage-expectation bar on `/chat` and `/explore` explaining the 5-hour free demonstration allowance (`N of 100 AI search/chat queries left · resets at <local time>`), noting that exact code drill-downs and API key management do not consume quota.
  - Render a prominent quota-exceeded banner containing `<time data-local-epoch="{{ quota_exceeded.limit_reset_epoch }}">{{ quota_exceeded.limit_reset_iso }}</time>` whenever the limit is hit.
- **Browser Local Time Formatting & Live Updates ([`src/gosmart_dictionary_service/web/static/portal.js`](./src/gosmart_dictionary_service/web/static/portal.js)):**
  - Add `formatEpochLocalTime(epochSec)` using `Intl.DateTimeFormat` (`dateStyle` / `timeStyle` + `timeZoneName: "short"`) against the browser's system clock and timezone, hydrating all `[data-local-epoch]` elements on load.
  - Update `initChatForm()` to live-sync `#nav-quota-badge` and `#page-quota-bar` from `res.data.quota` on `200 OK`, and on `429` (`code === "quota_exceeded"`) display a clear message with the user's exact local browser reset time.

---

## Testing & Documentation Plan

1. **Unit Tests:**
   - [`tests/unit/test_auth_api.py`](./tests/unit/test_auth_api.py): Test `UserService` quota initialization, refill when `limit_rate_per_5h` or `limit_reset_epoch` is `None`/expired, atomic decrement down to `0`, `429` + `Retry-After` + `limit_reset_epoch` on `POST /api/v1/chat`, API key creation/listing not decrementing quota, and `PAID` / `INTERNAL_SERVICE` / `ADMIN` exemption.
   - [`tests/unit/test_web_portal.py`](./tests/unit/test_web_portal.py): Test navbar & page "queries left" counter rendering, `GET /explore?q=...` decrementing quota vs. `GET /explore?id=...` drill-down not decrementing quota, `429` HTML banner with `data-local-epoch` on `/explore` and `/chat`, and login refill.
   - [`tests/unit/test_mcp_service.py`](./tests/unit/test_mcp_service.py): Test HTTP-authenticated `search_dictionary` and `ask_dictionary_ai` consuming quota and raising `QuotaExceededError` at `0`, while `lookup_concept` / `inspect_entity` / `stdio` calls remain unmetered.
2. **Neo4j Integration Tests ([`tests/integration/test_auth_web_neo4j.py`](./tests/integration/test_auth_web_neo4j.py)):**
   - Using pre-test cleanup only (`test_id` policy per `AGENTS.md` §3–4), verify `:User` persistence of `limit_rate_per_5h` and `limit_reset_epoch`, missing-field backfill, atomic decrement to `0` (`QuotaExceededError`), and automatic refill once `now_epoch >= limit_reset_epoch`.
3. **Documentation Updates (`AGENTS.md` §1):**
   - Document `GOSMART_DS_LIMIT_PER_5H`, `:User` quota properties (`limit_rate_per_5h`, `limit_reset_epoch`), HTTP `429` contract, and metered vs. unmetered operations in [`README.md`](./README.md), [`docs/design_notes/architecture.md`](./docs/design_notes/architecture.md), and [`docs/zensical/docs/architecture.md`](./docs/zensical/docs/architecture.md).

---

## Verification Gate (Post-Approval)

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/unit -v
uv run pytest tests/integration/test_auth_web_neo4j.py -v
```
