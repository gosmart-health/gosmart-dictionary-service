"""Deterministic parsers for DICOM PS3.3 structured conditions, value domains, and edition detection."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any, Optional

from models.dictionary import ConditionExpr, ConditionOperator

from gosmart_dictionary_service.model.dicom.constants import normalize_dicom_tag_hex

_TAG_REF_PATTERN = re.compile(r"\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)")
_CONDITION_TRIGGER_PATTERN = re.compile(
    r"\b(?:Required\s+if|Shall\s+be\s+present\s+if|Mandatory\s+if|Required\s+for\s+images\s+where)\s+",
    re.IGNORECASE,
)
_TRAILING_BOILERPLATE_PATTERN = re.compile(
    r"(?:(?:\.\s*|;\s*|\s+)(?:May\s+be\s+present\s+otherwise|Shall\s+not\s+be\s+present\s+otherwise|"
    r"See\s+(?:Section|Note|Table)\b|Otherwise\b).*$)",
    re.IGNORECASE,
)
_DISQUALIFIER_PATTERN = re.compile(
    r"\b(?:"
    r"(?:greater|less|more|fewer|higher|lower)\s+than|"
    r"at\s+(?:least|most)|"
    r"(?:every|each|all|any)\s+(?:frame|item|slice|element|value)|"
    r"for\s+any\s+frame|"
    r"of\s+this\s+frame|"
    r"in\s+any\b|"
    r"not\s+sufficient|insufficient|"
    r"does\s+not\s+require|"
    r"defined\s+in\s+annex|"
    r"paired\s+structure|"
    r"non-human|"
    r"temporally\s+related|"
    r"derived\s+from|"
    r"converted\s+from|"
    r"same\s+as|"
    r"equal\s+to\s+the\s+value\s+of|"
    r"ratio\s+of|"
    r"module\s+exists|"
    r"not\s+apply"
    r")\b",
    re.IGNORECASE,
)

# Normalize compound "is present and equals/has a value of ..." phrases so boolean splitting does not break them.
_PRESENT_AND_EQ_PATTERN = re.compile(
    r"\bis\s+present\s+(?:and\s+(?:equals|has\s+(?:a\s+)?values?\s+of|is)|with\s+(?:a\s+)?values?\s+of)\b",
    re.IGNORECASE,
)
_PRESENT_AND_HAS_VALUE_PATTERN = re.compile(
    r"\bis\s+present\s+and\s+has\s+a\s+value\b",
    re.IGNORECASE,
)

_EITHER_OR_PRESENT_PATTERN = re.compile(
    r"^(?:either\s+)?[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+or\s+"
    r"[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+(?:is|are)\s+present$",
    re.IGNORECASE,
)
_NEITHER_NOR_PRESENT_PATTERN = re.compile(
    r"^neither\s+[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+nor\s+"
    r"[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+(?:is|are)\s+present$",
    re.IGNORECASE,
)
_BOTH_AND_PRESENT_PATTERN = re.compile(
    r"^(?:both\s+)?[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+and\s+"
    r"[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)\s+are\s+present$",
    re.IGNORECASE,
)
_SOP_CLASS_LIST_PATTERN = re.compile(
    r"^(?:whose\s+)?SOP\s+Class\s+is\s+one\s+of\s+the\s+following\s*:\s*(.+)$",
    re.IGNORECASE,
)
_QUOTED_UID_PATTERN = re.compile(r'["\']([0-9]+(?:\.[0-9]+)+)["\']')

_SINGLE_TAG_PRESENT_PATTERN = re.compile(
    r"^(?:(?:the\s+)?(?:value\s+of\s+)?)?[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)"
    r"(?:\s+at\s+the\s+image\s+level)?\s+(?:is\s+present|is\s+used|exists)$",
    re.IGNORECASE,
)
_SINGLE_TAG_ABSENT_PATTERN = re.compile(
    r"^(?:(?:the\s+)?(?:value\s+of\s+)?)?[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)"
    r"(?:\s+at\s+the\s+image\s+level)?\s+(?:is\s+not\s+present|is\s+absent|is\s+not\s+used|is\s+empty)$",
    re.IGNORECASE,
)
_SINGLE_TAG_COMPARE_PATTERN = re.compile(
    r"^(?:(?:the\s+)?(?:value\s+of\s+)?)?[^()]*?\(([0-9A-Fa-f]{4}),\s*([0-9A-Fa-f]{4})\)"
    r"(?:\s+Value\s+(\d+))?"
    r"(?:\s+at\s+the\s+image\s+level)?\s+"
    r"(?P<op>"
    r"is\s+not|does\s+not\s+equal|!=|equals\s+other\s+than|is\s+other\s+than|has\s+(?:a\s+)?values?\s+other\s+than|"
    r"equals|is|=|has\s+(?:a\s+)?values?\s+of|has\s+the\s+value"
    r")\s+(?P<rhs>.+)$",
    re.IGNORECASE,
)
_NEGATED_OP_PATTERN = re.compile(r"(?:not|!=|other\s+than)", re.IGNORECASE)
_OR_SPLIT_PATTERN = re.compile(r"(?:\s*,\s*or\s+(?:if\s+)?|\s+or\s+(?:if\s+)?)", re.IGNORECASE)
_AND_SPLIT_PATTERN = re.compile(r"(?:\s*,\s*and\s+(?:if\s+)?|\s+and\s+(?:if\s+)?)", re.IGNORECASE)
_VALUE_LIST_SPLIT_PATTERN = re.compile(r"(?:\s*,\s*or\s+|\s+or\s+|,\s*)", re.IGNORECASE)

_QUOTED_LITERAL_PATTERN = re.compile(r'^(?:"([^"]+)"|\'([^\']+)\')$')
_UPPER_CODE_LITERAL_PATTERN = re.compile(r"^(?=.*[A-Z])[A-Z0-9_]+(?: [A-Z0-9_]+){0,3}$")
_NUMERIC_LITERAL_PATTERN = re.compile(r"^(?:[+-]?\d+(?:\.\d+)?|[0-9A-F]{2,8}H)$")

# Value-domain extraction constants (PS3.3 Enumerated Values / Defined Terms)
_VR_SPLIT_PATTERN = re.compile(r"\s+or\s+|[,/|]", re.IGNORECASE)
_VR_TOKEN_PATTERN = re.compile(r"^[A-Z]{2}$")
_INTEGER_VRS: frozenset[str] = frozenset({"IS", "SL", "SS", "SV", "UL", "US", "UV"})
_CODE_DOMAIN_VRS: frozenset[str] = frozenset({"CS", "SH", "LO"})
_HEX_INT_TOKEN_PATTERN = re.compile(r"^[0-9A-F]{2,8}H$")
_DEC_INT_TOKEN_PATTERN = re.compile(r"^[+-]?\d+$")
_DESC_CS_TOKEN_PATTERN = re.compile(r"^[A-Z0-9_]+(?: [A-Z0-9_]+)*$")
_POSITIONAL_PRELUDE_PATTERN = re.compile(r"(?:\b(?:for\s+)?value\s+\d+\b|:\s*$)", re.IGNORECASE)
_DEFINED_TERMS_REF_PATTERN = re.compile(r"\bdefined\s+terms?\b", re.IGNORECASE)
_DESC_PROSE_TERMINATORS: tuple[str, ...] = (
    "note",
    "required if",
    "if this attribute",
    "once this value",
    "shall ",
    "see section",
    "when this attribute",
    "this attribute",
    "enumerated values:",
    "enumerated value:",
    "defined terms:",
    "defined term:",
)

_EDITION_PATTERN = re.compile(r"\b(20[12]\d[a-z])\b")


def _extract_single_condition_clause(text: str) -> Optional[str]:
    """Locate the single normative condition clause in a PS3.3 conditional statement or description."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None

    triggers = list(_CONDITION_TRIGGER_PATTERN.finditer(normalized))
    if len(triggers) != 1:
        return None

    match = triggers[0]
    remainder = normalized[match.end() :]
    # Condition clauses in Innolitics plain text reside on a single paragraph line.
    first_line = remainder.splitlines()[0].strip() if remainder else ""
    if not first_line:
        return None

    # Strip trailing non-conditional boilerplate ("May be present otherwise.", "See Note 6.", etc.)
    cleaned = _TRAILING_BOILERPLATE_PATTERN.sub("", first_line).strip()
    # Stop at the end of the condition sentence (preserving dots inside DICOM UIDs).
    sentence_end = re.search(r"(?:;\s*|\.(?:\s+(?=[A-Z])|$))", cleaned)
    if sentence_end is not None:
        cleaned = cleaned[: sentence_end.start()].strip()
    cleaned = cleaned.rstrip(".;:").strip()
    if not cleaned:
        return None

    if _DISQUALIFIER_PATTERN.search(cleaned):
        return None

    return cleaned


def _parse_value_literals(rhs: str, *, is_positional: bool) -> Optional[tuple[str, ...]]:
    """Parse one or more DICOM literal tokens from the RHS of an equality predicate."""
    cleaned = rhs.strip().rstrip(".").strip()
    if not cleaned:
        return None

    # First check if the entire RHS is a single quoted literal (may contain commas/spaces/or)
    single_quoted = _QUOTED_LITERAL_PATTERN.match(cleaned)
    if single_quoted:
        val = (single_quoted.group(1) if single_quoted.group(1) is not None else single_quoted.group(2) or "").strip()
        return (val,) if val else None

    raw_parts = [part.strip() for part in _VALUE_LIST_SPLIT_PATTERN.split(cleaned)]
    if not raw_parts or any(not part for part in raw_parts):
        return None

    values: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        quoted = _QUOTED_LITERAL_PATTERN.match(part)
        if quoted:
            token = (quoted.group(1) if quoted.group(1) is not None else quoted.group(2) or "").strip()
            if not token:
                return None
            if is_positional and _NUMERIC_LITERAL_PATTERN.match(token):
                return None
        elif _UPPER_CODE_LITERAL_PATTERN.match(part):
            token = part
        elif not is_positional and _NUMERIC_LITERAL_PATTERN.match(part):
            token = part
        else:
            return None

        if token not in seen:
            seen.add(token)
            values.append(token)

    return tuple(values) if values else None


def _parse_atomic_predicate(clause: str) -> Optional[ConditionExpr]:
    """Parse a single tag-anchored atomic DICOM condition predicate."""
    cleaned = clause.strip()
    if not cleaned:
        return None

    # Normalize "is present and has a value of ..." -> "equals ..." and "is present and has a value" -> "is present"
    cleaned = _PRESENT_AND_EQ_PATTERN.sub("equals", cleaned)
    cleaned = _PRESENT_AND_HAS_VALUE_PATTERN.sub("is present", cleaned)

    # 1. SOP Class list ("whose SOP Class is one of the following: CT ("1.2.840...") or MR ("1.2.840...")")
    sop_match = _SOP_CLASS_LIST_PATTERN.match(cleaned)
    if sop_match:
        uids: list[str] = []
        seen_uids: set[str] = set()
        for uid in _QUOTED_UID_PATTERN.findall(sop_match.group(1)):
            if uid not in seen_uids:
                seen_uids.add(uid)
                uids.append(uid)
        if not uids:
            return None
        if len(uids) == 1:
            return ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag="00080016", value=uids[0])
        return ConditionExpr(operator=ConditionOperator.TAG_IN, tag="00080016", values=tuple(uids))

    # 2. Multi-tag presence / absence combinators
    either_match = _EITHER_OR_PRESENT_PATTERN.match(cleaned)
    if either_match:
        t1 = normalize_dicom_tag_hex(f"{either_match.group(1)}{either_match.group(2)}")
        t2 = normalize_dicom_tag_hex(f"{either_match.group(3)}{either_match.group(4)}")
        return ConditionExpr(
            operator=ConditionOperator.OR,
            children=(
                ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t1),
                ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t2),
            ),
        )

    neither_match = _NEITHER_NOR_PRESENT_PATTERN.match(cleaned)
    if neither_match:
        t1 = normalize_dicom_tag_hex(f"{neither_match.group(1)}{neither_match.group(2)}")
        t2 = normalize_dicom_tag_hex(f"{neither_match.group(3)}{neither_match.group(4)}")
        return ConditionExpr(
            operator=ConditionOperator.AND,
            children=(
                ConditionExpr(
                    operator=ConditionOperator.NOT,
                    children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t1),),
                ),
                ConditionExpr(
                    operator=ConditionOperator.NOT,
                    children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t2),),
                ),
            ),
        )

    both_match = _BOTH_AND_PRESENT_PATTERN.match(cleaned)
    if both_match:
        t1 = normalize_dicom_tag_hex(f"{both_match.group(1)}{both_match.group(2)}")
        t2 = normalize_dicom_tag_hex(f"{both_match.group(3)}{both_match.group(4)}")
        return ConditionExpr(
            operator=ConditionOperator.AND,
            children=(
                ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t1),
                ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=t2),
            ),
        )

    # Reject any remaining single-tag candidate that mentions more than one (gggg,eeee) tag
    tag_matches = list(_TAG_REF_PATTERN.finditer(cleaned))
    if len(tag_matches) != 1:
        return None

    # 3. Single-tag presence / absence
    present_match = _SINGLE_TAG_PRESENT_PATTERN.match(cleaned)
    if present_match:
        tag = normalize_dicom_tag_hex(f"{present_match.group(1)}{present_match.group(2)}")
        return ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=tag)

    absent_match = _SINGLE_TAG_ABSENT_PATTERN.match(cleaned)
    if absent_match:
        tag = normalize_dicom_tag_hex(f"{absent_match.group(1)}{absent_match.group(2)}")
        return ConditionExpr(
            operator=ConditionOperator.NOT,
            children=(ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag=tag),),
        )

    # 4. Single-tag equality / set membership / negated equality
    cmp_match = _SINGLE_TAG_COMPARE_PATTERN.match(cleaned)
    if cmp_match:
        tag = normalize_dicom_tag_hex(f"{cmp_match.group(1)}{cmp_match.group(2)}")
        is_positional = cmp_match.group(3) is not None
        op_text = cmp_match.group("op")
        rhs = cmp_match.group("rhs")
        literals = _parse_value_literals(rhs, is_positional=is_positional)
        if not literals:
            return None

        if len(literals) == 1:
            base = ConditionExpr(operator=ConditionOperator.TAG_EQUALS, tag=tag, value=literals[0])
        else:
            base = ConditionExpr(operator=ConditionOperator.TAG_IN, tag=tag, values=literals)

        if _NEGATED_OP_PATTERN.search(op_text):
            return ConditionExpr(operator=ConditionOperator.NOT, children=(base,))
        return base

    return None


def _has_clause_anchor(text: str) -> bool:
    """Return True if a clause fragment has a DICOM tag reference or explicit SOP Class UID anchor."""
    return bool(_TAG_REF_PATTERN.search(text) or _SOP_CLASS_LIST_PATTERN.match(text.strip()))


def _split_top_level(clause: str, pattern: re.Pattern[str]) -> list[str]:
    """Split a clause only at boolean operator occurrences where both sides carry tag/SOP anchors."""
    parts: list[str] = []
    start = 0
    for match in pattern.finditer(clause):
        left = clause[start : match.start()].strip()
        right = clause[match.end() :].strip()
        if _has_clause_anchor(left) and _has_clause_anchor(right):
            parts.append(left)
            start = match.end()
    parts.append(clause[start:].strip())
    return parts


def _parse_and_clause(clause: str) -> Optional[ConditionExpr]:
    """Parse an atomic clause or an AND-conjunction of atomic clauses (all-or-nothing)."""
    normalized = _PRESENT_AND_EQ_PATTERN.sub("equals", clause.strip())
    normalized = _PRESENT_AND_HAS_VALUE_PATTERN.sub("is present", normalized)

    atomic = _parse_atomic_predicate(normalized)
    if atomic is not None:
        return atomic

    parts = _split_top_level(normalized, _AND_SPLIT_PATTERN)
    if len(parts) <= 1:
        return None

    children: list[ConditionExpr] = []
    for part in parts:
        expr = _parse_atomic_predicate(part)
        if expr is None:
            return None
        children.append(expr)
    return ConditionExpr(operator=ConditionOperator.AND, children=tuple(children))


def _parse_boolean_clause(clause: str) -> Optional[ConditionExpr]:
    """Parse a boolean clause supporting top-level OR over AND-conjunctions (all-or-nothing)."""
    normalized = _PRESENT_AND_EQ_PATTERN.sub("equals", clause.strip())
    normalized = _PRESENT_AND_HAS_VALUE_PATTERN.sub("is present", normalized)

    # Try single atomic or AND-only clause first (handles "either A or B is present" and "A is X or Y").
    direct = _parse_and_clause(normalized)
    if direct is not None:
        return direct

    parts = _split_top_level(normalized, _OR_SPLIT_PATTERN)
    if len(parts) <= 1:
        return None

    children: list[ConditionExpr] = []
    for part in parts:
        expr = _parse_and_clause(part)
        if expr is None:
            return None
        children.append(expr)
    return ConditionExpr(operator=ConditionOperator.OR, children=tuple(children))


@lru_cache(maxsize=4096)
def parse_structured_condition(text: Optional[str]) -> Optional[ConditionExpr]:
    """Conservatively parse a PS3.3 conditional statement or attribute description into ``ConditionExpr``.

    Returns ``None`` whenever the condition is prose-only, ambiguous, multi-branch, or mixes
    non-tag clinical/external-world prose with tag checks so callers cleanly fall back to
    ``CONDITIONAL_UNVERIFIED`` without false positives.
    """
    if not text or not isinstance(text, str):
        return None
    if "(" not in text:
        return None
    if not _TAG_REF_PATTERN.search(text):
        return None

    clause = _extract_single_condition_clause(text)
    if not clause:
        return None
    return _parse_boolean_clause(clause)


def serialize_structured_condition(expr: Optional[ConditionExpr]) -> Optional[str]:
    """Serialize a ``ConditionExpr`` to a compact deterministic JSON string for Neo4j storage."""
    if expr is None:
        return None
    return expr.model_dump_json()


def deserialize_structured_condition(raw: Any) -> Optional[ConditionExpr]:
    """Deserialize a stored ``structured_condition_json`` string (or dict/ConditionExpr) into ``ConditionExpr``."""
    if raw is None:
        return None
    if isinstance(raw, ConditionExpr):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            return ConditionExpr.model_validate_json(cleaned)
        except Exception:
            return None
    if isinstance(raw, dict):
        try:
            return ConditionExpr.model_validate(raw)
        except Exception:
            return None
    return None


def _normalize_vr_tokens(vr: str | Sequence[str] | None) -> tuple[str, ...]:
    if vr is None:
        return ()
    if isinstance(vr, str):
        parts = _VR_SPLIT_PATTERN.split(vr.strip())
    else:
        parts = [str(item) for item in vr]
    tokens: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tok = part.strip().upper()
        if _VR_TOKEN_PATTERN.match(tok) and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tuple(tokens)


def _is_domain_token_line(line: str, *, is_integer_vr: bool, allow_lo_len: bool) -> bool:
    if not line:
        return False
    lower = line.lower()
    if lower in ("note", "notes") or lower.startswith("note:"):
        return False
    if is_integer_vr:
        return bool(_HEX_INT_TOKEN_PATTERN.match(line.upper()) or _DEC_INT_TOKEN_PATTERN.match(line))
    max_len = 32 if allow_lo_len else 16
    return len(line) <= max_len and bool(_DESC_CS_TOKEN_PATTERN.match(line))


def _is_domain_terminator_line(line: str) -> bool:
    lower = line.lower()
    if lower in ("note", "notes"):
        return True
    return any(lower.startswith(prefix) for prefix in _DESC_PROSE_TERMINATORS)


@lru_cache(maxsize=4096)
def _parse_description_value_domain_cached(
    description: str,
    vr_tokens: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    vr_set = set(vr_tokens)
    has_code_vr = bool(vr_set & _CODE_DOMAIN_VRS)
    has_int_vr = bool(vr_set & _INTEGER_VRS)
    if not has_code_vr and not has_int_vr:
        return (), ()

    is_integer_vr = has_int_vr and not has_code_vr
    allow_lo_len = "LO" in vr_set and "CS" not in vr_set and "SH" not in vr_set

    lines = [raw.strip() for raw in description.splitlines()]
    enum_headers: list[int] = []
    dt_headers: list[int] = []
    for idx, line in enumerate(lines):
        lower = line.lower()
        if lower in ("enumerated values:", "enumerated value:"):
            enum_headers.append(idx)
        elif lower in ("defined terms:", "defined term:"):
            dt_headers.append(idx)

    def _extract_single_section(header_indices: list[int]) -> tuple[str, ...]:
        if len(header_indices) != 1:
            return ()
        header_idx = header_indices[0]
        for prev_idx in range(header_idx - 1, -1, -1):
            prev_line = lines[prev_idx]
            if not prev_line:
                continue
            if _POSITIONAL_PRELUDE_PATTERN.search(prev_line):
                return ()
            break

        tokens: list[str] = []
        seen: set[str] = set()
        non_token_streak = 0
        for line in lines[header_idx + 1 :]:
            if not line:
                continue
            if _is_domain_terminator_line(line):
                break
            if _is_domain_token_line(line, is_integer_vr=is_integer_vr, allow_lo_len=allow_lo_len):
                non_token_streak = 0
                if line not in seen:
                    seen.add(line)
                    tokens.append(line)
            else:
                non_token_streak += 1
                if not tokens or non_token_streak >= 2:
                    break
        return tuple(tokens)

    return _extract_single_section(enum_headers), _extract_single_section(dt_headers)


def parse_description_value_domain(
    description: Optional[str],
    vr: str | Sequence[str] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Conservatively extract inline PS3.3 ``(enumerated_values, defined_terms)`` from a description."""
    if not description or not isinstance(description, str):
        return (), ()
    vr_tokens = _normalize_vr_tokens(vr)
    if not vr_tokens:
        return (), ()
    return _parse_description_value_domain_cached(description, vr_tokens)


def aggregate_global_element_value_domain(
    descriptions: Sequence[Optional[str]],
    vr: str | Sequence[str] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Aggregate globally invariant ``(enumerated_values, defined_terms)`` across defining modules.

    Safety rules prevent false over-constraining on module-varying tags like ``Modality`` or
    ``PhotometricInterpretation``:
    - ``enumerated_values`` is populated ONLY when at least one defining module declares inline
      Enumerated Values, ZERO defining modules declare or reference Defined Terms, and ALL
      declaring modules agree on the exact same set of Enumerated Values.
    - ``defined_terms`` is populated when ``enumerated_values`` is empty and at least one
      defining module declares inline Defined Terms (deterministic union).
    """
    vr_tokens = _normalize_vr_tokens(vr)
    if not vr_tokens:
        return (), ()

    ev_sets: list[tuple[str, ...]] = []
    ev_frozensets: set[frozenset[str]] = set()
    dt_values: list[str] = []
    dt_seen: set[str] = set()
    references_defined_terms = False

    for raw_desc in descriptions:
        if not raw_desc or not isinstance(raw_desc, str):
            continue
        if _DEFINED_TERMS_REF_PATTERN.search(raw_desc):
            references_defined_terms = True
        ev, dt = _parse_description_value_domain_cached(raw_desc, vr_tokens)
        if ev:
            ev_sets.append(ev)
            ev_frozensets.add(frozenset(ev))
        for term in dt:
            if term not in dt_seen:
                dt_seen.add(term)
                dt_values.append(term)

    if ev_sets and not references_defined_terms and not dt_values and len(ev_frozensets) == 1:
        return ev_sets[0], ()

    if dt_values:
        return (), tuple(dt_values)

    return (), ()


def detect_dicom_edition_from_references(references: Mapping[str, str]) -> Optional[str]:
    """Best-effort detection of the latest DICOM standard edition (e.g. ``'2024a'``) from ``references.json``."""
    editions: set[str] = set()
    for content in references.values():
        if not isinstance(content, str):
            continue
        for match in _EDITION_PATTERN.findall(content):
            editions.add(match)
    if not editions:
        return None
    return max(editions)


__all__ = [
    "parse_structured_condition",
    "serialize_structured_condition",
    "deserialize_structured_condition",
    "parse_description_value_domain",
    "aggregate_global_element_value_domain",
    "detect_dicom_edition_from_references",
]
