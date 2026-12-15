"""Service for DICOM dictionary specification lookups backed by Neo4j."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, LiteralString, Optional, cast

from models.dictionary import (
    CiodSpecification,
    ConfidentialityProfileSpec,
    ContextGroupSpecification,
    DefiningModuleRef,
    DictionaryServiceStatus,
    ElementDictionaryEntry,
    ElementRequirementSpec,
    FuncGroupMacroSpec,
    ModuleUsage,
    ModuleUsageSpec,
    resolve_module_usage,
)
from neo4j import AsyncManagedTransaction

from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.dicom.constants import normalize_dicom_tag_hex
from gosmart_dictionary_service.model.dicom.spec_parser import (
    aggregate_global_element_value_domain,
    deserialize_structured_condition,
    parse_structured_condition,
)
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_NOT_FOUND,
    STATUS_OK,
    Result,
)
from gosmart_dictionary_service.service.system_service import normalize_test_id

logger = get_logger("gosmart_ds.dicom_dictionary")

_DEFAULT_DICTIONARY_VERSION = "unknown"
_DEFAULT_FUNC_GROUP_SCOPE = "SHARED_OR_PER_FRAME"
_MAX_AMBIGUOUS_PREVIEW = 5
_CURVE_DATA_WILDCARD_ID = "50XXXXXX"

# Standard DICOM PS3.5 UID format: dot-separated numeric components (max 64 chars).
_DICOM_UID_PATTERN = re.compile(r"^[0-9]+(\.[0-9]+)+$")
_DICOM_VR_SPLIT_PATTERN = re.compile(r"\s+or\s+|[,/|]", re.IGNORECASE)
_DICOM_VR_TOKEN_PATTERN = re.compile(r"^[A-Z]{2}$")
_DICOM_CID_PREFIX_PATTERN = re.compile(r"^cid(?:[\s_-]+|$|(?=[0-9]))", re.IGNORECASE)
_DICOM_CID_VALUE_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")

_VALID_CONTAINER_TYPES: frozenset[str] = frozenset({"module", "macro"})

_REQUIRED_DICOM_NODE_LABELS: tuple[str, ...] = (
    "DicomCIOD",
    "DicomConfidentialityProfile",
    "DicomElement",
    "DicomMacro",
    "DicomModule",
    "DicomSOPClass",
    "DicomStandardReference",
)
_ALLOWED_DICOM_NODE_LABELS: frozenset[str] = frozenset(_REQUIRED_DICOM_NODE_LABELS)

_MATCH_CIOD_BY_NAME_QUERY: LiteralString = """
MATCH (ciod:DicomCIOD)
WHERE (($test_id IS NULL AND ciod.test_id IS NULL) OR ($test_id IS NOT NULL AND ciod.test_id = $test_id))
  AND ciod.name =~ $name_regex
OPTIONAL MATCH (sop:DicomSOPClass)-[impl:IMPLEMENTS_CIOD]->(ciod)
WHERE (($test_id IS NULL AND sop.test_id IS NULL) OR ($test_id IS NOT NULL AND sop.test_id = $test_id))
  AND (($test_id IS NULL AND impl.test_id IS NULL) OR ($test_id IS NOT NULL AND impl.test_id = $test_id))
RETURN ciod.ciod_id AS ciod_id,
       ciod.name AS ciod_name,
       collect(DISTINCT CASE WHEN sop IS NOT NULL THEN {
           sop_class_uid: sop.sop_class_uid,
           sop_class_name: sop.name
       } END) AS sop_classes
ORDER BY ciod.name ASC
"""

_FETCH_CIOD_BY_UID_QUERY: LiteralString = """
MATCH (sop:DicomSOPClass)
WHERE (($test_id IS NULL AND sop.test_id IS NULL) OR ($test_id IS NOT NULL AND sop.test_id = $test_id))
  AND sop.sop_class_uid = $sop_class_uid
OPTIONAL MATCH (sop)-[impl:IMPLEMENTS_CIOD]->(ciod:DicomCIOD)
WHERE (($test_id IS NULL AND impl.test_id IS NULL) OR ($test_id IS NOT NULL AND impl.test_id = $test_id))
  AND (($test_id IS NULL AND ciod.test_id IS NULL) OR ($test_id IS NOT NULL AND ciod.test_id = $test_id))
OPTIONAL MATCH (ciod)-[hm:HAS_MODULE]->(m:DicomModule)
WHERE (($test_id IS NULL AND hm.test_id IS NULL) OR ($test_id IS NOT NULL AND hm.test_id = $test_id))
  AND (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
WITH sop, ciod,
     collect(DISTINCT CASE WHEN m IS NOT NULL THEN {
         module_id: m.module_id,
         module_name: m.name,
         information_entity: hm.information_entity,
         usage: hm.usage,
         conditional_statement: hm.conditional_statement,
         structured_condition_json: hm.structured_condition_json
     } END) AS modules
OPTIONAL MATCH (ciod)-[hf:HAS_FUNC_GROUP_MACRO]->(fgm:DicomMacro)
WHERE (($test_id IS NULL AND hf.test_id IS NULL) OR ($test_id IS NOT NULL AND hf.test_id = $test_id))
  AND (($test_id IS NULL AND fgm.test_id IS NULL) OR ($test_id IS NOT NULL AND fgm.test_id = $test_id))
RETURN sop.sop_class_uid AS sop_class_uid,
       sop.name AS sop_class_name,
       ciod.ciod_id AS ciod_id,
       ciod.name AS ciod_name,
       modules,
       collect(DISTINCT CASE WHEN fgm IS NOT NULL THEN {
           macro_id: fgm.macro_id,
           macro_name: fgm.name,
           usage: hf.usage,
           module_type: hf.module_type,
           conditional_statement: hf.conditional_statement,
           structured_condition_json: hf.structured_condition_json
       } END) AS func_group_macros
"""

_FETCH_CIOD_BY_ID_QUERY: LiteralString = """
MATCH (ciod:DicomCIOD)
WHERE (($test_id IS NULL AND ciod.test_id IS NULL) OR ($test_id IS NOT NULL AND ciod.test_id = $test_id))
  AND ciod.ciod_id = $ciod_id
OPTIONAL MATCH (ciod)-[hm:HAS_MODULE]->(m:DicomModule)
WHERE (($test_id IS NULL AND hm.test_id IS NULL) OR ($test_id IS NOT NULL AND hm.test_id = $test_id))
  AND (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
WITH ciod,
     collect(DISTINCT CASE WHEN m IS NOT NULL THEN {
         module_id: m.module_id,
         module_name: m.name,
         information_entity: hm.information_entity,
         usage: hm.usage,
         conditional_statement: hm.conditional_statement,
         structured_condition_json: hm.structured_condition_json
     } END) AS modules
OPTIONAL MATCH (ciod)-[hf:HAS_FUNC_GROUP_MACRO]->(fgm:DicomMacro)
WHERE (($test_id IS NULL AND hf.test_id IS NULL) OR ($test_id IS NOT NULL AND hf.test_id = $test_id))
  AND (($test_id IS NULL AND fgm.test_id IS NULL) OR ($test_id IS NOT NULL AND fgm.test_id = $test_id))
RETURN ciod.ciod_id AS ciod_id,
       ciod.name AS ciod_name,
       modules,
       collect(DISTINCT CASE WHEN fgm IS NOT NULL THEN {
           macro_id: fgm.macro_id,
           macro_name: fgm.name,
           usage: hf.usage,
           module_type: hf.module_type,
           conditional_statement: hf.conditional_statement,
           structured_condition_json: hf.structured_condition_json
       } END) AS func_group_macros
"""

_FETCH_MODULE_ELEMENTS_QUERY: LiteralString = """
MATCH (m:DicomModule)
WHERE (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
  AND toLower(m.module_id) = toLower($container_id)
OPTIONAL MATCH (m)-[r:USES_ELEMENT]->(e:DicomElement)
WHERE (($test_id IS NULL AND r.test_id IS NULL) OR ($test_id IS NOT NULL AND r.test_id = $test_id))
  AND (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
RETURN m.module_id AS container_id,
       m.name AS container_name,
       'module' AS container_type,
       EXISTS {
           MATCH (dup:DicomMacro)
           WHERE (($test_id IS NULL AND dup.test_id IS NULL) OR ($test_id IS NOT NULL AND dup.test_id = $test_id))
             AND toLower(dup.macro_id) = toLower(m.module_id)
       } AS has_macro_collision,
       collect(DISTINCT CASE WHEN r IS NOT NULL THEN {
           path: r.path,
           rel_tag: r.tag,
           tag_hex: e.tag_hex,
           requirement_type: r.requirement_type,
           keyword: e.keyword,
           element_name: e.name,
           description: r.description,
           structured_condition_json: r.structured_condition_json,
           link_to_standard: r.link_to_standard,
           external_reference_urls: r.external_reference_urls
       } END) AS elements
LIMIT 1
"""

_FETCH_MACRO_ELEMENTS_QUERY: LiteralString = """
MATCH (mc:DicomMacro)
WHERE (($test_id IS NULL AND mc.test_id IS NULL) OR ($test_id IS NOT NULL AND mc.test_id = $test_id))
  AND toLower(mc.macro_id) = toLower($container_id)
OPTIONAL MATCH (mc)-[r:USES_ELEMENT]->(e:DicomElement)
WHERE (($test_id IS NULL AND r.test_id IS NULL) OR ($test_id IS NOT NULL AND r.test_id = $test_id))
  AND (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
RETURN mc.macro_id AS container_id,
       mc.name AS container_name,
       'macro' AS container_type,
       false AS has_macro_collision,
       collect(DISTINCT CASE WHEN r IS NOT NULL THEN {
           path: r.path,
           rel_tag: r.tag,
           tag_hex: e.tag_hex,
           requirement_type: r.requirement_type,
           keyword: e.keyword,
           element_name: e.name,
           description: r.description,
           structured_condition_json: r.structured_condition_json,
           link_to_standard: r.link_to_standard,
           external_reference_urls: r.external_reference_urls
       } END) AS elements
LIMIT 1
"""

_FETCH_ELEMENT_BY_TAG_HEX_QUERY: LiteralString = """
MATCH (e:DicomElement)
WHERE (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
  AND e.tag_hex = $tag_hex
OPTIONAL MATCH (e)-[hcp:HAS_CONFIDENTIALITY_PROFILE]->(cp:DicomConfidentialityProfile)
WHERE (($test_id IS NULL AND hcp.test_id IS NULL) OR ($test_id IS NOT NULL AND hcp.test_id = $test_id))
  AND (($test_id IS NULL AND cp.test_id IS NULL) OR ($test_id IS NOT NULL AND cp.test_id = $test_id))
WITH e, cp
OPTIONAL MATCH (m:DicomModule)-[u:USES_ELEMENT]->(e)
WHERE (($test_id IS NULL AND u.test_id IS NULL) OR ($test_id IS NOT NULL AND u.test_id = $test_id))
  AND (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
RETURN e.tag_hex AS tag_hex,
       e.tag AS tag,
       e.keyword AS keyword,
       e.name AS name,
       e.vr AS vr,
       e.vm AS vm,
       e.is_retired AS is_retired,
       e.description AS description,
       e.enumerated_values AS enumerated_values,
       e.defined_terms AS defined_terms,
       CASE WHEN cp IS NOT NULL THEN {
           attribute_id: cp.attribute_id,
           tag: cp.tag,
           name: cp.name,
           std_comp_iod: cp.std_comp_iod,
           basic_profile: cp.basic_profile,
           clean_desc_opt: cp.clean_desc_opt,
           clean_graph_opt: cp.clean_graph_opt,
           clean_struct_cont_opt: cp.clean_struct_cont_opt,
           rtn_dev_id_opt: cp.rtn_dev_id_opt,
           rtn_inst_id_opt: cp.rtn_inst_id_opt,
           rtn_long_full_dates_opt: cp.rtn_long_full_dates_opt,
           rtn_long_modif_dates_opt: cp.rtn_long_modif_dates_opt,
           rtn_pat_chars_opt: cp.rtn_pat_chars_opt,
           rtn_safe_priv_opt: cp.rtn_safe_priv_opt,
           rtn_uids_opt: cp.rtn_uids_opt
       } END AS confidentiality_profile,
       collect(DISTINCT CASE WHEN m IS NOT NULL THEN {
           module_id: m.module_id,
           module_name: m.name,
           is_retired: coalesce(m.is_retired, false)
       } END) AS defining_modules,
       collect(DISTINCT CASE WHEN u IS NOT NULL AND u.description IS NOT NULL
           THEN u.description END) AS usage_descriptions
LIMIT 1
"""

_FETCH_REPEATING_GROUP_ELEMENTS_QUERY: LiteralString = """
MATCH (e:DicomElement)
WHERE (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
  AND e.tag_hex CONTAINS 'X'
OPTIONAL MATCH (e)-[hcp:HAS_CONFIDENTIALITY_PROFILE]->(cp:DicomConfidentialityProfile)
WHERE (($test_id IS NULL AND hcp.test_id IS NULL) OR ($test_id IS NOT NULL AND hcp.test_id = $test_id))
  AND (($test_id IS NULL AND cp.test_id IS NULL) OR ($test_id IS NOT NULL AND cp.test_id = $test_id))
WITH e, cp
OPTIONAL MATCH (m:DicomModule)-[u:USES_ELEMENT]->(e)
WHERE (($test_id IS NULL AND u.test_id IS NULL) OR ($test_id IS NOT NULL AND u.test_id = $test_id))
  AND (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
RETURN e.tag_hex AS tag_hex,
       e.tag AS tag,
       e.keyword AS keyword,
       e.name AS name,
       e.vr AS vr,
       e.vm AS vm,
       e.is_retired AS is_retired,
       e.description AS description,
       e.enumerated_values AS enumerated_values,
       e.defined_terms AS defined_terms,
       CASE WHEN cp IS NOT NULL THEN {
           attribute_id: cp.attribute_id,
           tag: cp.tag,
           name: cp.name,
           std_comp_iod: cp.std_comp_iod,
           basic_profile: cp.basic_profile,
           clean_desc_opt: cp.clean_desc_opt,
           clean_graph_opt: cp.clean_graph_opt,
           clean_struct_cont_opt: cp.clean_struct_cont_opt,
           rtn_dev_id_opt: cp.rtn_dev_id_opt,
           rtn_inst_id_opt: cp.rtn_inst_id_opt,
           rtn_long_full_dates_opt: cp.rtn_long_full_dates_opt,
           rtn_long_modif_dates_opt: cp.rtn_long_modif_dates_opt,
           rtn_pat_chars_opt: cp.rtn_pat_chars_opt,
           rtn_safe_priv_opt: cp.rtn_safe_priv_opt,
           rtn_uids_opt: cp.rtn_uids_opt
       } END AS confidentiality_profile,
       collect(DISTINCT CASE WHEN m IS NOT NULL THEN {
           module_id: m.module_id,
           module_name: m.name,
           is_retired: coalesce(m.is_retired, false)
       } END) AS defining_modules,
       collect(DISTINCT CASE WHEN u IS NOT NULL AND u.description IS NOT NULL
           THEN u.description END) AS usage_descriptions
"""

_FETCH_CONFIDENTIALITY_PROFILE_BY_ATTR_ID_QUERY: LiteralString = """
MATCH (cp:DicomConfidentialityProfile)
WHERE (($test_id IS NULL AND cp.test_id IS NULL) OR ($test_id IS NOT NULL AND cp.test_id = $test_id))
  AND cp.attribute_id = $attribute_id
RETURN {
    attribute_id: cp.attribute_id,
    tag: cp.tag,
    name: cp.name,
    std_comp_iod: cp.std_comp_iod,
    basic_profile: cp.basic_profile,
    clean_desc_opt: cp.clean_desc_opt,
    clean_graph_opt: cp.clean_graph_opt,
    clean_struct_cont_opt: cp.clean_struct_cont_opt,
    rtn_dev_id_opt: cp.rtn_dev_id_opt,
    rtn_inst_id_opt: cp.rtn_inst_id_opt,
    rtn_long_full_dates_opt: cp.rtn_long_full_dates_opt,
    rtn_long_modif_dates_opt: cp.rtn_long_modif_dates_opt,
    rtn_pat_chars_opt: cp.rtn_pat_chars_opt,
    rtn_safe_priv_opt: cp.rtn_safe_priv_opt,
    rtn_uids_opt: cp.rtn_uids_opt
} AS confidentiality_profile
LIMIT 1
"""

_FETCH_CONTEXT_GROUP_BY_CID_QUERY: LiteralString = """
MATCH (cg:DicomContextGroup)
WHERE (($test_id IS NULL AND cg.test_id IS NULL) OR ($test_id IS NOT NULL AND cg.test_id = $test_id))
  AND toLower(toString(cg.cid)) = toLower($cid)
OPTIONAL MATCH (cg)-[inc:INCLUDES_CONCEPT]->(c:Concept)
WHERE (($test_id IS NULL AND inc.test_id IS NULL) OR ($test_id IS NOT NULL AND inc.test_id = $test_id))
  AND (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
RETURN toString(cg.cid) AS cid,
       cg.name AS name,
       cg.is_extensible AS is_extensible,
       collect(DISTINCT CASE WHEN c IS NOT NULL THEN {
           coding_scheme_designator: coalesce(inc.coding_scheme_designator, c.vocabulary_id),
           code_value: coalesce(inc.code_value, c.code),
           code_meaning: coalesce(inc.code_meaning, c.display)
       } END) AS concepts
LIMIT 1
"""

_FETCH_DICOM_DICTIONARY_VERSION_QUERY: LiteralString = """
MATCH (sys:System)
WHERE (($test_id IS NULL AND sys.test_id IS NULL) OR ($test_id IS NOT NULL AND sys.test_id = $test_id))
  AND sys.dicom_dictionary_version IS NOT NULL
RETURN sys.dicom_dictionary_version AS dictionary_version
LIMIT 1
"""


def _is_dicom_uid(value: str) -> bool:
    """Return True if ``value`` conforms to DICOM UID numeric dot-delimited syntax."""
    return len(value) <= 64 and bool(_DICOM_UID_PATTERN.match(value))


def _build_case_insensitive_cypher_regex(pattern: str) -> str:
    """Validate a regular expression and format it for Cypher case-insensitive ``=~`` matching."""
    re.compile(pattern)
    inner = pattern[4:] if pattern.startswith("(?i)") else pattern
    if inner.startswith("^") or inner.endswith("$"):
        return f"(?i){inner}"
    return f"(?i).*{inner}.*"


def _resolve_module_usage(raw_usage: Any, *, default: str = "U") -> ModuleUsage:
    """Resolve a Neo4j DICOM usage or requirement code to a ``ModuleUsage`` model."""
    return resolve_module_usage(raw_usage, default=default)


def _normalize_container_type(container_type: Optional[str]) -> Optional[str]:
    """Validate and normalize an optional container type qualifier ('module' or 'macro')."""
    if container_type is None:
        return None
    cleaned = container_type.strip().lower()
    if not cleaned:
        return None
    if cleaned not in _VALID_CONTAINER_TYPES:
        raise ValueError(f"Unsupported container_type '{container_type}'. Expected 'module' or 'macro'.")
    return cleaned


def _parse_allowed_vrs(raw_vr: Any) -> tuple[str, ...]:
    """Parse a DICOM PS3.6 VR string (e.g. 'DS', 'OB or OW', 'See Note 2') into valid 2-char VR codes."""
    if raw_vr is None:
        return ()
    text = str(raw_vr).strip()
    if not text:
        return ()
    vrs: list[str] = []
    seen: set[str] = set()
    for part in _DICOM_VR_SPLIT_PATTERN.split(text):
        token = part.strip().upper()
        if _DICOM_VR_TOKEN_PATTERN.match(token) and token not in seen:
            seen.add(token)
            vrs.append(token)
    return tuple(vrs)


def _matches_repeating_tag(pattern_hex: str, concrete_hex: str) -> bool:
    """Return True if an 8-char concrete hex tag matches a repeating-group pattern containing 'X'."""
    if len(pattern_hex) != 8 or len(concrete_hex) != 8:
        return False
    return all(p == "X" or p == c for p, c in zip(pattern_hex.upper(), concrete_hex.upper(), strict=True))


def _normalize_cid(raw_cid: str) -> str:
    """Normalize a DICOM PS3.16 Context Group ID (e.g. 'CID 29', 'cid-29', '29' -> '29')."""
    if not isinstance(raw_cid, str) or not raw_cid.strip():
        raise ValueError("DICOM Context Group identifier (cid) must be a non-empty string.")
    cleaned = _DICOM_CID_PREFIX_PATTERN.sub("", raw_cid.strip()).strip()
    if not cleaned or not _DICOM_CID_VALUE_PATTERN.match(cleaned):
        raise ValueError(f"Invalid DICOM Context Group identifier '{raw_cid}'.")
    return cleaned


def _optional_nonempty_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned if cleaned else None


def _build_element_requirement_specs(
    raw_elements: Sequence[dict[str, Any]] | None,
) -> list[ElementRequirementSpec]:
    """Construct deterministically sorted ``ElementRequirementSpec`` items from Neo4j rows."""
    specs: list[ElementRequirementSpec] = []
    for row in raw_elements or ():
        if not row or not row.get("path"):
            continue
        raw_tag_hex = _optional_nonempty_str(row.get("tag_hex"))
        if raw_tag_hex:
            tag_hex = raw_tag_hex.upper()
        else:
            raw_rel_tag = _optional_nonempty_str(row.get("rel_tag"))
            if not raw_rel_tag:
                continue
            try:
                tag_hex = normalize_dicom_tag_hex(raw_rel_tag)
            except ValueError:
                tag_hex = raw_rel_tag

        req_type = _resolve_module_usage(row.get("requirement_type"), default="None")
        description = _optional_nonempty_str(row.get("description"))
        conditional_statement = description if req_type.is_conditional else None
        structured_condition = (
            deserialize_structured_condition(row.get("structured_condition_json"))
            or parse_structured_condition(description)
            if req_type.is_conditional
            else None
        )
        ext_urls = tuple(
            cleaned
            for url in (row.get("external_reference_urls") or ())
            if (cleaned := _optional_nonempty_str(url)) is not None
        )
        specs.append(
            ElementRequirementSpec(
                path=str(row["path"]).strip(),
                tag=tag_hex,
                requirement_type=req_type,
                keyword=_optional_nonempty_str(row.get("keyword")),
                element_name=_optional_nonempty_str(row.get("element_name")),
                description=description,
                structured_condition=structured_condition,
                conditional_statement=conditional_statement,
                standard_url=_optional_nonempty_str(row.get("link_to_standard")),
                external_reference_urls=ext_urls,
            )
        )
    specs.sort(key=lambda item: (item.path, item.tag))
    return specs


def _build_confidentiality_profile(
    raw_profile: dict[str, Any] | None,
) -> Optional[ConfidentialityProfileSpec]:
    """Construct a ``ConfidentialityProfileSpec`` from a Neo4j projection dictionary."""
    if not raw_profile or not raw_profile.get("attribute_id") or not raw_profile.get("basic_profile"):
        return None
    return ConfidentialityProfileSpec(
        attribute_id=str(raw_profile["attribute_id"]).strip(),
        tag=str(raw_profile.get("tag") or raw_profile["attribute_id"]).strip(),
        name=str(raw_profile.get("name") or "").strip(),
        std_comp_iod=bool(raw_profile.get("std_comp_iod")),
        basic_profile=str(raw_profile["basic_profile"]).strip(),
        clean_desc_opt=_optional_nonempty_str(raw_profile.get("clean_desc_opt")),
        clean_graph_opt=_optional_nonempty_str(raw_profile.get("clean_graph_opt")),
        clean_struct_cont_opt=_optional_nonempty_str(raw_profile.get("clean_struct_cont_opt")),
        rtn_dev_id_opt=_optional_nonempty_str(raw_profile.get("rtn_dev_id_opt")),
        rtn_inst_id_opt=_optional_nonempty_str(raw_profile.get("rtn_inst_id_opt")),
        rtn_long_full_dates_opt=_optional_nonempty_str(raw_profile.get("rtn_long_full_dates_opt")),
        rtn_long_modif_dates_opt=_optional_nonempty_str(raw_profile.get("rtn_long_modif_dates_opt")),
        rtn_pat_chars_opt=_optional_nonempty_str(raw_profile.get("rtn_pat_chars_opt")),
        rtn_safe_priv_opt=_optional_nonempty_str(raw_profile.get("rtn_safe_priv_opt")),
        rtn_uids_opt=_optional_nonempty_str(raw_profile.get("rtn_uids_opt")),
    )


def _build_defining_modules(
    raw_modules: Sequence[dict[str, Any]] | None,
) -> tuple[DefiningModuleRef, ...]:
    """Construct deterministically sorted, deduplicated ``DefiningModuleRef`` items from Neo4j rows."""
    by_id: dict[str, DefiningModuleRef] = {}
    for item in raw_modules or ():
        if not isinstance(item, dict):
            continue
        module_id = _optional_nonempty_str(item.get("module_id"))
        if not module_id:
            continue
        module_name = _optional_nonempty_str(item.get("module_name")) or module_id
        is_retired = bool(item.get("is_retired"))
        existing = by_id.get(module_id)
        if existing is None:
            by_id[module_id] = DefiningModuleRef(
                module_id=module_id,
                module_name=module_name,
                is_retired=is_retired,
            )
        elif is_retired and not existing.is_retired:
            by_id[module_id] = DefiningModuleRef(
                module_id=existing.module_id,
                module_name=existing.module_name,
                is_retired=True,
            )
    return tuple(by_id[key] for key in sorted(by_id))


def _normalize_string_tuple(raw: Any) -> tuple[str, ...]:
    if not raw or isinstance(raw, (str, bytes)):
        return ()
    items: list[str] = []
    seen: set[str] = set()
    for val in raw:
        cleaned = _optional_nonempty_str(val)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items)


def _build_element_dictionary_entry(
    row: dict[str, Any],
    *,
    profile_override: dict[str, Any] | None = None,
) -> ElementDictionaryEntry:
    """Construct an immutable ``ElementDictionaryEntry`` from a Neo4j projection row."""
    tag_hex = str(row["tag_hex"]).strip().upper()
    formatted_tag = _optional_nonempty_str(row.get("tag")) or (
        f"({tag_hex[:4]},{tag_hex[4:]})" if len(tag_hex) == 8 else None
    )
    allowed_vrs = _parse_allowed_vrs(row.get("vr"))
    raw_profile = row.get("confidentiality_profile") or profile_override
    conf_profile = _build_confidentiality_profile(raw_profile if isinstance(raw_profile, dict) else None)
    raw_defining_modules = row.get("defining_modules")
    defining_modules = _build_defining_modules(
        raw_defining_modules
        if isinstance(raw_defining_modules, Sequence) and not isinstance(raw_defining_modules, str)
        else None
    )

    enumerated_values = _normalize_string_tuple(row.get("enumerated_values"))
    defined_terms = _normalize_string_tuple(row.get("defined_terms"))
    if not enumerated_values and not defined_terms:
        raw_descs = row.get("usage_descriptions")
        if isinstance(raw_descs, Sequence) and not isinstance(raw_descs, str):
            enumerated_values, defined_terms = aggregate_global_element_value_domain(raw_descs, allowed_vrs)

    return ElementDictionaryEntry(
        tag=tag_hex,
        formatted_tag=formatted_tag,
        keyword=str(row.get("keyword") or "").strip(),
        name=_optional_nonempty_str(row.get("name")),
        allowed_vrs=allowed_vrs,
        vm_spec=str(row.get("vm") or "").strip(),
        is_retired=bool(row.get("is_retired")),
        description=_optional_nonempty_str(row.get("description")),
        enumerated_values=enumerated_values,
        defined_terms=defined_terms,
        ps315_confidentiality_basic=bool(conf_profile is not None and conf_profile.basic_profile),
        confidentiality_profile=conf_profile,
        defining_modules=defining_modules,
    )


def _build_context_group_specification(row: dict[str, Any]) -> ContextGroupSpecification:
    """Construct an immutable ``ContextGroupSpecification`` from a Neo4j projection row."""
    cid = str(row["cid"]).strip()
    name = _optional_nonempty_str(row.get("name")) or f"CID {cid}"
    raw_extensible = row.get("is_extensible")
    is_extensible = True if raw_extensible is None else bool(raw_extensible)

    concept_pairs: set[tuple[str, str]] = set()
    for concept_row in row.get("concepts") or ():
        if not isinstance(concept_row, dict):
            continue
        scheme = _optional_nonempty_str(concept_row.get("coding_scheme_designator"))
        code = _optional_nonempty_str(concept_row.get("code_value"))
        if scheme and code:
            concept_pairs.add((scheme, code))

    return ContextGroupSpecification(
        cid=cid,
        name=name,
        is_extensible=is_extensible,
        concepts=frozenset(concept_pairs),
    )


def _build_ciod_specification(
    *,
    sop_class_uid: str,
    ciod_id: str,
    ciod_name: str,
    raw_modules: Sequence[dict[str, Any]] | None,
    raw_func_group_macros: Sequence[dict[str, Any]] | None,
) -> CiodSpecification:
    """Construct an immutable ``CiodSpecification`` from Neo4j projection rows."""
    modules_list: list[ModuleUsageSpec] = []
    for row in raw_modules or ():
        if not row or not row.get("module_id"):
            continue
        usage = _resolve_module_usage(row.get("usage"))
        cond_stmt = _optional_nonempty_str(row.get("conditional_statement"))
        structured_condition = (
            deserialize_structured_condition(row.get("structured_condition_json"))
            or parse_structured_condition(cond_stmt)
            if usage.is_conditional
            else None
        )
        modules_list.append(
            ModuleUsageSpec(
                module_id=str(row["module_id"]),
                module_name=str(row.get("module_name") or row["module_id"]),
                information_entity=str(row.get("information_entity") or ""),
                usage=usage,
                structured_condition=structured_condition,
                conditional_statement=cond_stmt,
            )
        )
    modules_list.sort(key=lambda item: (item.information_entity, item.module_id))

    macros_list: list[FuncGroupMacroSpec] = []
    for row in raw_func_group_macros or ():
        if not row or not row.get("macro_id"):
            continue
        raw_scope = row.get("module_type")
        scope = str(raw_scope).strip() if raw_scope and str(raw_scope).strip() else _DEFAULT_FUNC_GROUP_SCOPE
        usage = _resolve_module_usage(row.get("usage"))
        cond_stmt = _optional_nonempty_str(row.get("conditional_statement"))
        structured_condition = (
            deserialize_structured_condition(row.get("structured_condition_json"))
            or parse_structured_condition(cond_stmt)
            if usage.is_conditional
            else None
        )
        macros_list.append(
            FuncGroupMacroSpec(
                macro_id=str(row["macro_id"]),
                macro_name=str(row.get("macro_name") or row["macro_id"]),
                usage=usage,
                scope=scope,
                structured_condition=structured_condition,
                conditional_statement=cond_stmt,
            )
        )
    macros_list.sort(key=lambda item: item.macro_id)

    return CiodSpecification(
        sop_class_uid=sop_class_uid,
        ciod_id=ciod_id,
        ciod_name=ciod_name,
        modules=tuple(modules_list),
        func_group_macros=tuple(macros_list),
    )


def _build_node_count_query(nodes: Sequence[str]) -> LiteralString:
    """Build a label-anchored UNION ALL count query for validated DICOM node labels."""
    if not nodes:
        raise ValueError("At least one DICOM node label is required for health verification.")

    invalid_labels = [label for label in nodes if label not in _ALLOWED_DICOM_NODE_LABELS]
    if invalid_labels:
        raise ValueError(f"Unsupported DICOM node label(s): {', '.join(invalid_labels)}")

    clauses = [
        (
            f"MATCH (n:{label}) "
            "WHERE (($test_id IS NULL AND n.test_id IS NULL) OR ($test_id IS NOT NULL AND n.test_id = $test_id)) "
            f"RETURN '{label}' AS label, count(n) AS count"
        )
        for label in nodes
    ]
    return cast(LiteralString, "\nUNION ALL\n".join(clauses))


class DicomDictionaryService:
    """Service layer for DICOM PS3.3/PS3.6/PS3.15/PS3.16 dictionary specification queries."""

    def __init__(
        self,
        *,
        neo4j: Optional[Neo4jClient] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self._neo4j = neo4j or neo4j_client
        self._settings = settings or get_settings()

    async def get_health(self, *, test_id: Optional[str] = None) -> DictionaryServiceStatus:
        """Verify every required DICOM node label has at least one node in Neo4j."""
        nodes = list(_REQUIRED_DICOM_NODE_LABELS)
        norm_test_id = normalize_test_id(test_id)
        try:
            result = await self._neo4j.read_transaction(self._get_health, nodes, test_id=norm_test_id)
        except Exception as exc:
            logger.warning("dicom_dictionary_health_check_failed", error=str(exc))
            return DictionaryServiceStatus(
                available=False,
                dictionary_version=_DEFAULT_DICTIONARY_VERSION,
                detail=f"Neo4j health check failed: {exc}",
            )

        return DictionaryServiceStatus(
            available=bool(result["available"]),
            dictionary_version=str(result.get("dictionary_version", _DEFAULT_DICTIONARY_VERSION)),
            detail=result.get("detail"),
        )

    async def _get_health(
        self,
        tx: AsyncManagedTransaction,
        nodes: Sequence[str],
        *,
        test_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Count nodes for each DICOM label in ``nodes`` and ensure every count is > 0."""
        query = _build_node_count_query(nodes)
        norm_test_id = normalize_test_id(test_id)
        result = await tx.run(query, {"test_id": norm_test_id})
        records = await result.data()

        counts: dict[str, int] = {label: 0 for label in nodes}
        for row in records:
            label = row.get("label")
            if label in counts:
                counts[label] = int(row.get("count") or 0)

        missing_labels = [label for label in nodes if counts[label] <= 0]
        available = len(missing_labels) == 0
        detail = None if available else f"Empty DICOM dictionary node label(s): {', '.join(missing_labels)}"

        dictionary_version = _DEFAULT_DICTIONARY_VERSION
        if available:
            ver_res = await tx.run(_FETCH_DICOM_DICTIONARY_VERSION_QUERY, {"test_id": norm_test_id})
            ver_rows = await ver_res.data()
            stored_version = (
                _optional_nonempty_str(ver_rows[0].get("dictionary_version"))
                if ver_rows and isinstance(ver_rows[0], dict)
                else None
            )
            configured_version = _optional_nonempty_str(self._settings.DICOM_DICTIONARY_VERSION)
            if stored_version:
                dictionary_version = stored_version
            elif configured_version:
                dictionary_version = configured_version
            else:
                dictionary_version = (
                    f"gosmart-ds-{self._settings.APP_VERSION}"
                    f"-el{counts.get('DicomElement', 0)}-ciod{counts.get('DicomCIOD', 0)}"
                )

        return {
            "available": available,
            "dictionary_version": dictionary_version,
            "counts": counts,
            "missing_labels": missing_labels,
            "detail": detail,
        }

    async def get_ciod_specification(
        self,
        sop_class_uid_or_name: str,
        *,
        test_id: Optional[str] = None,
    ) -> Result[Optional[CiodSpecification]]:
        """Resolve a SOP Class UID or DicomCIOD name regex to its Composite IOD, Modules, and Macros."""
        query_value = (sop_class_uid_or_name or "").strip()
        if not query_value:
            return Result[Optional[CiodSpecification]](
                status=STATUS_BAD_REQUEST,
                message="SOP Class UID or DicomCIOD name must be a non-empty string.",
                value_type="None",
                value=None,
            )

        is_uid = _is_dicom_uid(query_value)
        name_regex: Optional[str] = None
        if not is_uid:
            try:
                name_regex = _build_case_insensitive_cypher_regex(query_value)
            except re.error as exc:
                return Result[Optional[CiodSpecification]](
                    status=STATUS_BAD_REQUEST,
                    message=f"Invalid DicomCIOD name regular expression '{query_value}': {exc}",
                    value_type="None",
                    value=None,
                )

        norm_test_id = normalize_test_id(test_id)
        try:
            return await self._neo4j.read_transaction(
                self._get_ciod_specification,
                query_value,
                is_uid=is_uid,
                name_regex=name_regex,
                test_id=norm_test_id,
            )
        except Exception as exc:
            logger.warning("dicom_ciod_lookup_failed", query=query_value, error=str(exc))
            return Result[Optional[CiodSpecification]](
                status=STATUS_INTERNAL_ERROR,
                message=f"Neo4j query failed while resolving CIOD specification for '{query_value}': {exc}",
                value_type="None",
                value=None,
            )

    async def _get_ciod_specification(
        self,
        tx: AsyncManagedTransaction,
        query_value: str,
        *,
        is_uid: bool,
        name_regex: Optional[str],
        test_id: Optional[str] = None,
    ) -> Result[Optional[CiodSpecification]]:
        """Execute Neo4j lookup for a SOP Class UID or case-insensitive DicomCIOD name pattern."""
        norm_test_id = normalize_test_id(test_id)
        uid: Optional[str] = query_value if is_uid else None
        extra_sop_uids: list[str] = []
        matched_ciod_id: Optional[str] = None

        if not is_uid:
            assert name_regex is not None
            match_res = await tx.run(
                _MATCH_CIOD_BY_NAME_QUERY,
                {"name_regex": name_regex, "test_id": norm_test_id},
            )
            matches = await match_res.data()
            count = len(matches)
            if count == 0:
                return Result[Optional[CiodSpecification]](
                    status=STATUS_NOT_FOUND,
                    message=f"No DicomCIOD found matching name pattern '{query_value}'.",
                    value_type="None",
                    value=None,
                )

            selected: Optional[dict[str, Any]] = None
            if count == 1:
                selected = matches[0]
            else:
                exact_matches = [
                    row for row in matches if str(row.get("ciod_name") or "").strip().lower() == query_value.lower()
                ]
                if len(exact_matches) == 1:
                    selected = exact_matches[0]
                else:
                    names = [str(row.get("ciod_name") or row.get("ciod_id") or "") for row in matches]
                    preview = ", ".join(f"'{name}'" for name in names[:_MAX_AMBIGUOUS_PREVIEW])
                    if count > _MAX_AMBIGUOUS_PREVIEW:
                        preview = f"{preview}, ... (+{count - _MAX_AMBIGUOUS_PREVIEW} more)"
                    return Result[Optional[CiodSpecification]](
                        status=STATUS_BAD_REQUEST,
                        message=(
                            f"Ambiguous DicomCIOD name '{query_value}': matched {count} nodes ({preview}). "
                            "Specify a more specific DicomCIOD name or SOP Class UID."
                        ),
                        value_type="None",
                        value=None,
                    )

            matched_ciod_id = str(selected["ciod_id"])
            sop_classes = sorted(
                [
                    entry
                    for entry in (selected.get("sop_classes") or [])
                    if isinstance(entry, dict) and entry.get("sop_class_uid")
                ],
                key=lambda entry: str(entry["sop_class_uid"]),
            )
            if sop_classes:
                uid = str(sop_classes[0]["sop_class_uid"])
                extra_sop_uids = [str(entry["sop_class_uid"]) for entry in sop_classes[1:]]

        if uid is not None:
            fetch_res = await tx.run(
                _FETCH_CIOD_BY_UID_QUERY,
                {"sop_class_uid": uid, "test_id": norm_test_id},
            )
            rows = await fetch_res.data()
            if not rows:
                return Result[Optional[CiodSpecification]](
                    status=STATUS_NOT_FOUND,
                    message=f"No DicomSOPClass found for SOP Class UID '{uid}'.",
                    value_type="None",
                    value=None,
                )

            row = rows[0]
            sop_class_name = str(row.get("sop_class_name") or uid)
            ciod_id = row.get("ciod_id")
            if not ciod_id:
                return Result[Optional[CiodSpecification]](
                    status=STATUS_NOT_FOUND,
                    message=f"DicomSOPClass '{sop_class_name}' (UID '{uid}') is not linked to any DicomCIOD.",
                    value_type="None",
                    value=None,
                )

            ciod_name = str(row.get("ciod_name") or ciod_id)
            spec = _build_ciod_specification(
                sop_class_uid=str(row.get("sop_class_uid") or uid),
                ciod_id=str(ciod_id),
                ciod_name=ciod_name,
                raw_modules=row.get("modules"),
                raw_func_group_macros=row.get("func_group_macros"),
            )
            message = f"Resolved DicomCIOD '{ciod_name}' for DicomSOPClass '{sop_class_name}' (UID '{uid}')."
            if extra_sop_uids:
                message += f" Additional SOP Class UIDs implementing this CIOD: {', '.join(extra_sop_uids)}."
            return Result[Optional[CiodSpecification]](
                status=STATUS_OK,
                message=message,
                value_type="CiodSpecification",
                value=spec,
            )

        assert matched_ciod_id is not None
        ciod_res = await tx.run(
            _FETCH_CIOD_BY_ID_QUERY,
            {"ciod_id": matched_ciod_id, "test_id": norm_test_id},
        )
        ciod_rows = await ciod_res.data()
        if not ciod_rows:
            return Result[Optional[CiodSpecification]](
                status=STATUS_NOT_FOUND,
                message=f"DicomCIOD '{matched_ciod_id}' could not be loaded.",
                value_type="None",
                value=None,
            )

        ciod_row = ciod_rows[0]
        ciod_name = str(ciod_row.get("ciod_name") or matched_ciod_id)
        spec = _build_ciod_specification(
            sop_class_uid="",
            ciod_id=str(ciod_row.get("ciod_id") or matched_ciod_id),
            ciod_name=ciod_name,
            raw_modules=ciod_row.get("modules"),
            raw_func_group_macros=ciod_row.get("func_group_macros"),
        )
        return Result[Optional[CiodSpecification]](
            status=STATUS_OK,
            message=f"Resolved DicomCIOD '{ciod_name}' (ciod_id='{spec.ciod_id}'; no associated DicomSOPClass UID).",
            value_type="CiodSpecification",
            value=spec,
        )

    async def get_container_elements(
        self,
        container_id: str,
        *,
        container_type: Optional[str] = None,
        test_id: Optional[str] = None,
    ) -> Result[Optional[list[ElementRequirementSpec]]]:
        """Return attribute requirement rules for a DICOM Module or Macro container."""
        query_id = (container_id or "").strip()
        if not query_id:
            return Result[Optional[list[ElementRequirementSpec]]](
                status=STATUS_BAD_REQUEST,
                message="DICOM container_id must be a non-empty string.",
                value_type="None",
                value=None,
            )

        try:
            norm_container_type = _normalize_container_type(container_type)
        except ValueError as exc:
            return Result[Optional[list[ElementRequirementSpec]]](
                status=STATUS_BAD_REQUEST,
                message=str(exc),
                value_type="None",
                value=None,
            )

        norm_test_id = normalize_test_id(test_id)
        try:
            return await self._neo4j.read_transaction(
                self._get_container_elements,
                query_id,
                container_type=norm_container_type,
                test_id=norm_test_id,
            )
        except Exception as exc:
            logger.warning(
                "dicom_container_elements_lookup_failed",
                container_id=query_id,
                container_type=norm_container_type,
                error=str(exc),
            )
            return Result[Optional[list[ElementRequirementSpec]]](
                status=STATUS_INTERNAL_ERROR,
                message=f"Neo4j query failed while loading elements for container '{query_id}': {exc}",
                value_type="None",
                value=None,
            )

    async def _get_container_elements(
        self,
        tx: AsyncManagedTransaction,
        container_id: str,
        *,
        container_type: Optional[str] = None,
        test_id: Optional[str] = None,
    ) -> Result[Optional[list[ElementRequirementSpec]]]:
        """Execute Neo4j lookup for a DicomModule or DicomMacro container's USES_ELEMENT rules."""
        norm_test_id = normalize_test_id(test_id)
        params = {"container_id": container_id, "test_id": norm_test_id}
        row: Optional[dict[str, Any]] = None

        if container_type in (None, "module"):
            mod_res = await tx.run(_FETCH_MODULE_ELEMENTS_QUERY, params)
            mod_rows = await mod_res.data()
            if mod_rows:
                row = mod_rows[0]

        if row is None and container_type in (None, "macro"):
            macro_res = await tx.run(_FETCH_MACRO_ELEMENTS_QUERY, params)
            macro_rows = await macro_res.data()
            if macro_rows:
                row = macro_rows[0]

        if row is None:
            qualifier = f" ({container_type})" if container_type else ""
            return Result[Optional[list[ElementRequirementSpec]]](
                status=STATUS_NOT_FOUND,
                message=f"No DICOM container{qualifier} found for identifier '{container_id}'.",
                value_type="None",
                value=None,
            )

        resolved_id = str(row.get("container_id") or container_id)
        resolved_name = str(row.get("container_name") or resolved_id)
        resolved_type = str(row.get("container_type") or container_type or "module")
        specs = _build_element_requirement_specs(row.get("elements"))
        label = "DicomModule" if resolved_type == "module" else "DicomMacro"
        message = f"Resolved {len(specs)} element requirement(s) for {label} '{resolved_name}' (id='{resolved_id}')."
        if container_type is None and bool(row.get("has_macro_collision")):
            message += " A DicomMacro shares this identifier; pass container_type='macro' to query the Macro instead."
        return Result[Optional[list[ElementRequirementSpec]]](
            status=STATUS_OK,
            message=message,
            value_type="list[ElementRequirementSpec]",
            value=specs,
        )

    async def get_element_dictionary_entry(
        self,
        tag: str,
        *,
        test_id: Optional[str] = None,
    ) -> Result[Optional[ElementDictionaryEntry]]:
        """Return normative PS3.6 Data Element metadata, PS3.3 defining modules, and PS3.15 confidentiality flags."""
        raw_tag = (tag or "").strip()
        if not raw_tag:
            return Result[Optional[ElementDictionaryEntry]](
                status=STATUS_BAD_REQUEST,
                message="DICOM Data Element tag must be a non-empty string.",
                value_type="None",
                value=None,
            )

        try:
            tag_hex = normalize_dicom_tag_hex(raw_tag)
        except ValueError as exc:
            return Result[Optional[ElementDictionaryEntry]](
                status=STATUS_BAD_REQUEST,
                message=str(exc),
                value_type="None",
                value=None,
            )

        norm_test_id = normalize_test_id(test_id)
        try:
            return await self._neo4j.read_transaction(
                self._get_element_dictionary_entry,
                tag_hex,
                test_id=norm_test_id,
            )
        except Exception as exc:
            logger.warning("dicom_element_lookup_failed", tag=tag_hex, error=str(exc))
            return Result[Optional[ElementDictionaryEntry]](
                status=STATUS_INTERNAL_ERROR,
                message=f"Neo4j query failed while resolving DICOM Data Element '{tag_hex}': {exc}",
                value_type="None",
                value=None,
            )

    async def _get_element_dictionary_entry(
        self,
        tx: AsyncManagedTransaction,
        tag_hex: str,
        *,
        test_id: Optional[str] = None,
    ) -> Result[Optional[ElementDictionaryEntry]]:
        """Execute Neo4j lookup for a DicomElement (with repeating-group and PS3.15 wildcard resolution)."""
        norm_test_id = normalize_test_id(test_id)
        exact_res = await tx.run(
            _FETCH_ELEMENT_BY_TAG_HEX_QUERY,
            {"tag_hex": tag_hex, "test_id": norm_test_id},
        )
        exact_rows = await exact_res.data()
        matched_row: Optional[dict[str, Any]] = exact_rows[0] if exact_rows else None
        matched_via_repeating = False

        if matched_row is None and "X" not in tag_hex:
            rep_res = await tx.run(
                _FETCH_REPEATING_GROUP_ELEMENTS_QUERY,
                {"test_id": norm_test_id},
            )
            rep_rows = await rep_res.data()
            candidates = [
                candidate
                for candidate in rep_rows
                if candidate.get("tag_hex") and _matches_repeating_tag(str(candidate["tag_hex"]), tag_hex)
            ]
            if candidates:
                candidates.sort(key=lambda item: (str(item["tag_hex"]).upper().count("X"), str(item["tag_hex"])))
                matched_row = candidates[0]
                matched_via_repeating = True

        if matched_row is None:
            return Result[Optional[ElementDictionaryEntry]](
                status=STATUS_NOT_FOUND,
                message=f"No DicomElement found for tag '{tag_hex}'.",
                value_type="None",
                value=None,
            )

        profile_override: Optional[dict[str, Any]] = None
        if not matched_row.get("confidentiality_profile") and tag_hex.startswith("50"):
            wildcard_res = await tx.run(
                _FETCH_CONFIDENTIALITY_PROFILE_BY_ATTR_ID_QUERY,
                {"attribute_id": _CURVE_DATA_WILDCARD_ID, "test_id": norm_test_id},
            )
            wildcard_rows = await wildcard_res.data()
            if wildcard_rows and isinstance(wildcard_rows[0].get("confidentiality_profile"), dict):
                profile_override = wildcard_rows[0]["confidentiality_profile"]

        entry = _build_element_dictionary_entry(matched_row, profile_override=profile_override)
        label = entry.keyword or entry.name or entry.tag
        if matched_via_repeating:
            message = f"Resolved DicomElement '{label}' via repeating-group pattern '{entry.tag}' for tag '{tag_hex}'."
        else:
            message = f"Resolved DicomElement '{label}' (tag='{entry.tag}')."
        return Result[Optional[ElementDictionaryEntry]](
            status=STATUS_OK,
            message=message,
            value_type="ElementDictionaryEntry",
            value=entry,
        )

    async def get_context_group(
        self,
        cid: str,
        *,
        test_id: Optional[str] = None,
    ) -> Result[Optional[ContextGroupSpecification]]:
        """Return normative PS3.16 coded concepts and extensibility for a Context Group (CID)."""
        try:
            norm_cid = _normalize_cid(cid)
        except ValueError as exc:
            return Result[Optional[ContextGroupSpecification]](
                status=STATUS_BAD_REQUEST,
                message=str(exc),
                value_type="None",
                value=None,
            )

        norm_test_id = normalize_test_id(test_id)
        try:
            return await self._neo4j.read_transaction(
                self._get_context_group,
                norm_cid,
                test_id=norm_test_id,
            )
        except Exception as exc:
            logger.warning("dicom_context_group_lookup_failed", cid=norm_cid, error=str(exc))
            return Result[Optional[ContextGroupSpecification]](
                status=STATUS_INTERNAL_ERROR,
                message=f"Neo4j query failed while resolving DICOM Context Group 'CID {norm_cid}': {exc}",
                value_type="None",
                value=None,
            )

    async def _get_context_group(
        self,
        tx: AsyncManagedTransaction,
        cid: str,
        *,
        test_id: Optional[str] = None,
    ) -> Result[Optional[ContextGroupSpecification]]:
        """Execute Neo4j lookup for a DicomContextGroup and its INCLUDES_CONCEPT concepts."""
        norm_test_id = normalize_test_id(test_id)
        cg_res = await tx.run(
            _FETCH_CONTEXT_GROUP_BY_CID_QUERY,
            {"cid": cid, "test_id": norm_test_id},
        )
        rows = await cg_res.data()
        if not rows:
            return Result[Optional[ContextGroupSpecification]](
                status=STATUS_NOT_FOUND,
                message=f"No DicomContextGroup found for CID '{cid}'.",
                value_type="None",
                value=None,
            )

        spec = _build_context_group_specification(rows[0])
        return Result[Optional[ContextGroupSpecification]](
            status=STATUS_OK,
            message=f"Resolved DicomContextGroup 'CID {spec.cid}' ({spec.name}) with {len(spec.concepts)} concept(s).",
            value_type="ContextGroupSpecification",
            value=spec,
        )


dicom_dictionary_service = DicomDictionaryService()

__all__ = [
    "DicomDictionaryService",
    "dicom_dictionary_service",
]
