"""Service for DICOM dictionary specification lookups backed by Neo4j."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, LiteralString, Optional, cast

from models.dictionary import (
    CiodSpecification,
    ContextGroupSpecification,
    DictionaryServiceStatus,
    ElementDictionaryEntry,
    ElementRequirementSpec,
    FuncGroupMacroSpec,
    ModuleUsage,
    ModuleUsageSpec,
    module_usage,
)
from neo4j import AsyncManagedTransaction

from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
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

# Standard DICOM PS3.5 UID format: dot-separated numeric components (max 64 chars).
_DICOM_UID_PATTERN = re.compile(r"^[0-9]+(\.[0-9]+)+$")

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
         conditional_statement: hm.conditional_statement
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
           conditional_statement: hf.conditional_statement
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
         conditional_statement: hm.conditional_statement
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
           conditional_statement: hf.conditional_statement
       } END) AS func_group_macros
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


def _resolve_module_usage(raw_usage: Any) -> ModuleUsage:
    """Resolve a Neo4j DICOM usage code ('M', 'C', 'U', etc.) to a ``ModuleUsage`` model."""
    if isinstance(raw_usage, ModuleUsage):
        return raw_usage
    code = str(raw_usage or "").strip().upper()
    if code in module_usage:
        return module_usage[code]
    return ModuleUsage(spec=code or "U")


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
        modules_list.append(
            ModuleUsageSpec(
                module_id=str(row["module_id"]),
                module_name=str(row.get("module_name") or row["module_id"]),
                information_entity=str(row.get("information_entity") or ""),
                usage=_resolve_module_usage(row.get("usage")),
                conditional_statement=row.get("conditional_statement"),
            )
        )
    modules_list.sort(key=lambda item: (item.information_entity, item.module_id))

    macros_list: list[FuncGroupMacroSpec] = []
    for row in raw_func_group_macros or ():
        if not row or not row.get("macro_id"):
            continue
        raw_scope = row.get("module_type")
        scope = str(raw_scope).strip() if raw_scope and str(raw_scope).strip() else _DEFAULT_FUNC_GROUP_SCOPE
        macros_list.append(
            FuncGroupMacroSpec(
                macro_id=str(row["macro_id"]),
                macro_name=str(row.get("macro_name") or row["macro_id"]),
                usage=_resolve_module_usage(row.get("usage")),
                scope=scope,
                conditional_statement=row.get("conditional_statement"),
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

        return {
            "available": available,
            "dictionary_version": _DEFAULT_DICTIONARY_VERSION,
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

    async def get_container_elements(self, container_id: str) -> Optional[list[ElementRequirementSpec]]:
        """Return attribute requirement rules for a DICOM Module or Macro container."""
        raise NotImplementedError("DicomDictionaryService.get_container_elements is not yet implemented.")

    async def get_element_dictionary_entry(self, tag: str) -> Optional[ElementDictionaryEntry]:
        """Return normative PS3.6 Data Element metadata and PS3.15 confidentiality flags for a tag."""
        raise NotImplementedError("DicomDictionaryService.get_element_dictionary_entry is not yet implemented.")

    async def get_context_group(self, cid: str) -> Optional[ContextGroupSpecification]:
        """Return normative PS3.16 coded concepts and extensibility for a Context Group (CID)."""
        raise NotImplementedError("DicomDictionaryService.get_context_group is not yet implemented.")


dicom_dictionary_service = DicomDictionaryService()

__all__ = [
    "DicomDictionaryService",
    "dicom_dictionary_service",
]
