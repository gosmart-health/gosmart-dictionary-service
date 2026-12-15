"""Unit tests for DicomDictionaryService lookups and Neo4jClient.read_transaction."""

from __future__ import annotations

from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock

import pytest
from models.dictionary import ConditionExpr, ConditionOperator, DefiningModuleRef, module_usage

from gosmart_dictionary_service.core.config import Settings
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_NOT_FOUND,
    STATUS_OK,
)
from gosmart_dictionary_service.service import DicomDictionaryService, dicom_dictionary_service
from gosmart_dictionary_service.service.DicomDictionaryService import (
    _REQUIRED_DICOM_NODE_LABELS,
    _build_case_insensitive_cypher_regex,
    _build_defining_modules,
    _build_node_count_query,
    _is_dicom_uid,
    _matches_repeating_tag,
    _normalize_cid,
    _normalize_container_type,
    _parse_allowed_vrs,
)
from tests.conftest import make_test_settings


class _FakeAsyncResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeAsyncTx:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        batches: list[list[dict[str, Any]]] | None = None,
    ) -> None:
        self._batches: list[list[dict[str, Any]]] = list(batches) if batches is not None else [list(rows or [])]
        self._call_index = 0
        self.executed_queries: list[tuple[str, dict[str, Any] | None]] = []

    async def run(self, query: str, parameters: dict[str, Any] | None = None) -> _FakeAsyncResult:
        self.executed_queries.append((query, parameters))
        if self._call_index < len(self._batches):
            result_rows = self._batches[self._call_index]
        else:
            result_rows = []
        self._call_index += 1
        return _FakeAsyncResult(result_rows)


class _FakeReadNeo4jClient(Neo4jClient):
    def __init__(self, tx: _FakeAsyncTx | None = None, *, error: Exception | None = None) -> None:
        super().__init__(settings=make_test_settings(DEV_MODE=True))
        self._tx = tx
        self._error = error
        self.read_calls: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    async def read_transaction(
        self,
        transaction_fn: Callable[..., Awaitable[Any]],
        *args: Any,
        database: str | None = None,
        **kwargs: Any,
    ) -> Any:
        self.read_calls.append((transaction_fn, args, kwargs))
        if self._error is not None:
            raise self._error
        assert self._tx is not None
        return await transaction_fn(self._tx, *args, **kwargs)


def test_dicom_dictionary_service_defaults_and_injection() -> None:
    assert isinstance(dicom_dictionary_service, DicomDictionaryService)
    assert dicom_dictionary_service._neo4j is neo4j_client
    assert isinstance(dicom_dictionary_service._settings, Settings)

    custom_neo4j = Neo4jClient()
    custom_settings = make_test_settings(DEV_MODE=True)
    svc = DicomDictionaryService(neo4j=custom_neo4j, settings=custom_settings)
    assert svc._neo4j is custom_neo4j
    assert svc._settings is custom_settings


@pytest.mark.anyio
async def test_get_health_all_required_nodes_nonzero_returns_available_true() -> None:
    rows = [{"label": label, "count": idx + 1} for idx, label in enumerate(_REQUIRED_DICOM_NODE_LABELS)]
    fake_tx = _FakeAsyncTx(batches=[rows, [{"dictionary_version": "2024a"}]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    status = await svc.get_health(test_id="  test_health_ok  ")

    assert status.available is True
    assert status.dictionary_version == "2024a"
    assert status.detail is None
    assert len(fake_neo4j.read_calls) == 1
    assert len(fake_tx.executed_queries) == 2

    query, params = fake_tx.executed_queries[0]
    assert params == {"test_id": "test_health_ok"}
    for label in _REQUIRED_DICOM_NODE_LABELS:
        assert f"MATCH (n:{label})" in query
        assert f"RETURN '{label}' AS label, count(n) AS count" in query
    assert "DicomCIOD" in query
    assert "sys.dicom_dictionary_version" in fake_tx.executed_queries[1][0]


@pytest.mark.anyio
async def test_get_health_dictionary_version_fallback_tiers() -> None:
    rows = [{"label": label, "count": 10 if label == "DicomElement" else 3} for label in _REQUIRED_DICOM_NODE_LABELS]

    # Tier 2: Settings.DICOM_DICTIONARY_VERSION when :System has no version property
    svc_cfg = DicomDictionaryService(
        neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[rows, []])),
        settings=make_test_settings(DEV_MODE=True, DICOM_DICTIONARY_VERSION="2024b"),
    )
    status_cfg = await svc_cfg.get_health()
    assert status_cfg.available is True
    assert status_cfg.dictionary_version == "2024b"

    # Tier 3: Deterministic healthy graph fingerprint when neither Neo4j nor Settings specifies edition
    settings_default = make_test_settings(DEV_MODE=True, DICOM_DICTIONARY_VERSION=None)
    svc_fp = DicomDictionaryService(
        neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[rows, []])),
        settings=settings_default,
    )
    status_fp = await svc_fp.get_health()
    assert status_fp.available is True
    assert status_fp.dictionary_version == f"gosmart-ds-{settings_default.APP_VERSION}-el10-ciod3"


@pytest.mark.anyio
async def test_get_health_any_node_zero_returns_available_false() -> None:
    rows = [
        {"label": label, "count": 0 if label in ("DicomCIOD", "DicomMacro") else 5}
        for label in _REQUIRED_DICOM_NODE_LABELS
    ]
    fake_tx = _FakeAsyncTx(rows)
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    status = await svc.get_health()

    assert status.available is False
    assert status.dictionary_version == "unknown"
    assert status.detail is not None
    assert "DicomCIOD" in status.detail
    assert "DicomMacro" in status.detail
    assert fake_tx.executed_queries[0][1] == {"test_id": None}


@pytest.mark.anyio
async def test_get_health_missing_label_row_treated_as_zero() -> None:
    # Omit DicomStandardReference completely from Neo4j result rows
    rows = [{"label": label, "count": 3} for label in _REQUIRED_DICOM_NODE_LABELS if label != "DicomStandardReference"]
    fake_tx = _FakeAsyncTx(rows)
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    status = await svc.get_health()

    assert status.available is False
    assert status.dictionary_version == "unknown"
    assert status.detail == "Empty DICOM dictionary node label(s): DicomStandardReference"


@pytest.mark.anyio
async def test_get_health_neo4j_error_degrades_gracefully() -> None:
    fake_neo4j = _FakeReadNeo4jClient(error=RuntimeError("connection refused"))
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    status = await svc.get_health()

    assert status.available is False
    assert status.dictionary_version == "unknown"
    assert status.detail is not None
    assert "connection refused" in status.detail


def test_build_node_count_query_rejects_empty_or_disallowed_labels() -> None:
    with pytest.raises(ValueError, match="At least one DICOM node label"):
        _build_node_count_query([])

    with pytest.raises(ValueError, match="Unsupported DICOM node label"):
        _build_node_count_query(["DicomElement", "InjectedLabel) RETURN 1 //"])


def test_dicom_uid_and_cypher_regex_helpers() -> None:
    assert _is_dicom_uid("1.2.840.10008.5.1.4.1.1.2") is True
    assert _is_dicom_uid("1.2.3") is True
    assert _is_dicom_uid("CT Image") is False
    assert _is_dicom_uid("123456") is False
    assert _is_dicom_uid("1." + "2." * 40 + "3") is False  # > 64 chars

    assert _build_case_insensitive_cypher_regex("CT Image") == "(?i).*CT Image.*"
    assert _build_case_insensitive_cypher_regex("^CT Image$") == "(?i)^CT Image$"
    assert _build_case_insensitive_cypher_regex("(?i)CT Image") == "(?i).*CT Image.*"


@pytest.mark.anyio
async def test_get_ciod_specification_by_exact_uid_returns_spec() -> None:
    uid_row = {
        "sop_class_uid": "1.2.840.10008.5.1.4.1.1.2",
        "sop_class_name": "CT Image Storage",
        "ciod_id": "ct-image",
        "ciod_name": "CT Image",
        "modules": [
            {
                "module_id": "patient",
                "module_name": "Patient",
                "information_entity": "Patient",
                "usage": "M",
                "conditional_statement": None,
            },
            {
                "module_id": "image-plane",
                "module_name": "Image Plane",
                "information_entity": "Image",
                "usage": "C",
                "conditional_statement": (
                    "Required if Photometric Interpretation (0028,0004) has a value of PALETTE COLOR"
                ),
            },
        ],
        "func_group_macros": [
            {
                "macro_id": "pixel-measures",
                "macro_name": "Pixel Measures",
                "usage": "M",
                "module_type": "Multi-frame",
                "conditional_statement": None,
            },
            {
                "macro_id": "frame-content",
                "macro_name": "Frame Content",
                "usage": "C",
                "module_type": None,
                "conditional_statement": "Required if Multi-energy CT Acquisition (0018,9361) is YES.",
                "structured_condition_json": ConditionExpr(
                    operator=ConditionOperator.TAG_EQUALS,
                    tag="00189361",
                    value="YES",
                ).model_dump_json(),
            },
        ],
    }
    fake_tx = _FakeAsyncTx(batches=[[uid_row]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_ciod_specification(" 1.2.840.10008.5.1.4.1.1.2 ", test_id="  test_ciod_uid  ")

    assert res.status == STATUS_OK
    assert res.value_type == "CiodSpecification"
    assert "CT Image" in res.message
    assert "CT Image Storage" in res.message
    assert res.value is not None
    assert res.value.sop_class_uid == "1.2.840.10008.5.1.4.1.1.2"
    assert res.value.ciod_id == "ct-image"
    assert res.value.ciod_name == "CT Image"
    assert [m.module_id for m in res.value.modules] == ["image-plane", "patient"]
    assert res.value.modules[0].usage == module_usage["C"]
    assert res.value.modules[0].structured_condition == ConditionExpr(
        operator=ConditionOperator.TAG_EQUALS,
        tag="00280004",
        value="PALETTE COLOR",
    )
    assert res.value.modules[1].usage == module_usage["M"]
    assert res.value.modules[1].structured_condition is None
    assert [fgm.macro_id for fgm in res.value.func_group_macros] == ["frame-content", "pixel-measures"]
    assert res.value.func_group_macros[0].scope == "SHARED_OR_PER_FRAME"
    assert res.value.func_group_macros[0].structured_condition == ConditionExpr(
        operator=ConditionOperator.TAG_EQUALS,
        tag="00189361",
        value="YES",
    )
    assert res.value.func_group_macros[1].scope == "Multi-frame"
    assert res.value.func_group_macros[1].structured_condition is None

    assert len(fake_tx.executed_queries) == 1
    query, params = fake_tx.executed_queries[0]
    assert "MATCH (sop:DicomSOPClass)" in query
    assert params == {"sop_class_uid": "1.2.840.10008.5.1.4.1.1.2", "test_id": "test_ciod_uid"}


@pytest.mark.anyio
async def test_get_ciod_specification_by_ciod_name_singular_match_resolves_uid() -> None:
    name_matches = [
        {
            "ciod_id": "ct-image",
            "ciod_name": "CT Image",
            "sop_classes": [{"sop_class_uid": "1.2.840.10008.5.1.4.1.1.2", "sop_class_name": "CT Image Storage"}],
        }
    ]
    uid_row = {
        "sop_class_uid": "1.2.840.10008.5.1.4.1.1.2",
        "sop_class_name": "CT Image Storage",
        "ciod_id": "ct-image",
        "ciod_name": "CT Image",
        "modules": [],
        "func_group_macros": [],
    }
    fake_tx = _FakeAsyncTx(batches=[name_matches, [uid_row]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_ciod_specification("ct image")

    assert res.status == STATUS_OK
    assert res.value is not None
    assert res.value.sop_class_uid == "1.2.840.10008.5.1.4.1.1.2"
    assert res.value.ciod_id == "ct-image"
    assert len(fake_tx.executed_queries) == 2
    assert fake_tx.executed_queries[0][1] == {"name_regex": "(?i).*ct image.*", "test_id": None}
    assert fake_tx.executed_queries[1][1] == {"sop_class_uid": "1.2.840.10008.5.1.4.1.1.2", "test_id": None}


@pytest.mark.anyio
async def test_get_ciod_specification_by_ciod_name_exact_case_insensitive_disambiguates() -> None:
    # Matches 'CT Image' plus 'Enhanced CT Image'; exact case-insensitive match picks 'CT Image'
    name_matches = [
        {
            "ciod_id": "ct-image",
            "ciod_name": "CT Image",
            "sop_classes": [{"sop_class_uid": "1.2.840.10008.5.1.4.1.1.2", "sop_class_name": "CT Image Storage"}],
        },
        {
            "ciod_id": "enhanced-ct-image",
            "ciod_name": "Enhanced CT Image",
            "sop_classes": [
                {"sop_class_uid": "1.2.840.10008.5.1.4.1.1.2.1", "sop_class_name": "Enhanced CT Image Storage"}
            ],
        },
    ]
    uid_row = {
        "sop_class_uid": "1.2.840.10008.5.1.4.1.1.2",
        "sop_class_name": "CT Image Storage",
        "ciod_id": "ct-image",
        "ciod_name": "CT Image",
        "modules": [],
        "func_group_macros": [],
    }
    fake_tx = _FakeAsyncTx(batches=[name_matches, [uid_row]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_ciod_specification("CT Image")

    assert res.status == STATUS_OK
    assert res.value is not None
    assert res.value.ciod_id == "ct-image"


@pytest.mark.anyio
async def test_get_ciod_specification_by_ciod_name_ambiguous_returns_bad_request() -> None:
    name_matches = [
        {"ciod_id": "ct-image", "ciod_name": "CT Image", "sop_classes": []},
        {"ciod_id": "enhanced-ct-image", "ciod_name": "Enhanced CT Image", "sop_classes": []},
        {"ciod_id": "legacy-ct", "ciod_name": "Legacy Converted Enhanced CT Image", "sop_classes": []},
    ]
    fake_tx = _FakeAsyncTx(batches=[name_matches])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_ciod_specification("CT")

    assert res.status == STATUS_BAD_REQUEST
    assert res.value is None
    assert res.value_type == "None"
    assert "3 nodes" in res.message
    assert "CT Image" in res.message
    assert "Enhanced CT Image" in res.message


@pytest.mark.anyio
async def test_get_ciod_specification_by_ciod_name_without_sop_class_falls_back_to_ciod_id() -> None:
    name_matches = [
        {
            "ciod_id": "real-time-audio-waveform",
            "ciod_name": "Real-Time Audio Waveform",
            "sop_classes": [],
        }
    ]
    ciod_row = {
        "ciod_id": "real-time-audio-waveform",
        "ciod_name": "Real-Time Audio Waveform",
        "modules": [
            {
                "module_id": "patient",
                "module_name": "Patient",
                "information_entity": "Patient",
                "usage": "M",
                "conditional_statement": None,
            }
        ],
        "func_group_macros": [],
    }
    fake_tx = _FakeAsyncTx(batches=[name_matches, [ciod_row]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_ciod_specification("Real-Time Audio Waveform")

    assert res.status == STATUS_OK
    assert res.value is not None
    assert res.value.sop_class_uid == ""
    assert res.value.ciod_id == "real-time-audio-waveform"
    assert "no associated DicomSOPClass UID" in res.message
    assert len(res.value.modules) == 1


@pytest.mark.anyio
async def test_get_ciod_specification_not_found_and_validation_errors() -> None:
    # UID not found
    svc_empty = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[]])))
    res_uid = await svc_empty.get_ciod_specification("1.2.840.10008.5.1.4.1.1.9999")
    assert res_uid.status == STATUS_NOT_FOUND
    assert res_uid.value is None
    assert "1.2.840.10008.5.1.4.1.1.9999" in res_uid.message

    # Name not found
    svc_name_empty = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[]])))
    res_name = await svc_name_empty.get_ciod_specification("NonExistentCIOD")
    assert res_name.status == STATUS_NOT_FOUND
    assert res_name.value is None
    assert "NonExistentCIOD" in res_name.message

    # Blank input
    res_blank = await svc_empty.get_ciod_specification("   ")
    assert res_blank.status == STATUS_BAD_REQUEST
    assert res_blank.value is None

    # Invalid regex
    res_invalid = await svc_empty.get_ciod_specification("[unclosed")
    assert res_invalid.status == STATUS_BAD_REQUEST
    assert res_invalid.value is None
    assert "Invalid DicomCIOD name regular expression" in res_invalid.message

    # Neo4j failure
    svc_err = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(error=RuntimeError("db down")))
    res_err = await svc_err.get_ciod_specification("1.2.840.10008.5.1.4.1.1.2")
    assert res_err.status == STATUS_INTERNAL_ERROR
    assert res_err.value is None
    assert "db down" in res_err.message


@pytest.mark.anyio
async def test_neo4j_client_read_transaction_delegates_to_execute_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Neo4jClient(settings=make_test_settings(DEV_MODE=True, DB_DATABASE="custom_db"))
    captured: dict[str, Any] = {}

    class _FakeAsyncSession:
        async def __aenter__(self) -> "_FakeAsyncSession":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def execute_read(self, fn: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
            captured["fn"] = fn
            captured["args"] = args
            captured["kwargs"] = kwargs
            return await fn("mock_tx", *args, **kwargs)

    class _FakeAsyncDriver:
        def session(self, *, database: str) -> _FakeAsyncSession:
            captured["database"] = database
            return _FakeAsyncSession()

    monkeypatch.setattr(client, "get_async_driver", AsyncMock(return_value=_FakeAsyncDriver()))

    async def _sample_tx(tx: Any, labels: list[str], *, test_id: str | None = None) -> dict[str, Any]:
        return {"tx": tx, "labels": labels, "test_id": test_id}

    res = await client.read_transaction(_sample_tx, ["DicomElement"], test_id="t1")

    assert captured["database"] == "custom_db"
    assert res == {"tx": "mock_tx", "labels": ["DicomElement"], "test_id": "t1"}


def test_container_vr_repeating_tag_and_cid_helpers() -> None:
    assert _normalize_container_type(None) is None
    assert _normalize_container_type("   ") is None
    assert _normalize_container_type("Module") == "module"
    assert _normalize_container_type(" MACRO ") == "macro"
    with pytest.raises(ValueError, match="Unsupported container_type"):
        _normalize_container_type("ciod")

    assert _parse_allowed_vrs("DS") == ("DS",)
    assert _parse_allowed_vrs("OB or OW") == ("OB", "OW")
    assert _parse_allowed_vrs("US or SS or OW") == ("US", "SS", "OW")
    assert _parse_allowed_vrs("") == ()
    assert _parse_allowed_vrs(None) == ()
    assert _parse_allowed_vrs("See Note 2") == ()

    assert _matches_repeating_tag("002031XX", "00203105") is True
    assert _matches_repeating_tag("50XX0010", "50040010") is True
    assert _matches_repeating_tag("50XX0010", "60040010") is False
    assert _matches_repeating_tag("SHORT", "00203105") is False

    assert _normalize_cid("29") == "29"
    assert _normalize_cid("  CID 29  ") == "29"
    assert _normalize_cid("cid-4031") == "4031"
    assert _normalize_cid("CID_7484") == "7484"
    assert _normalize_cid("CID29") == "29"
    for bad_cid in ("", "   ", "CID", "CID ", "29; DROP"):
        with pytest.raises(ValueError):
            _normalize_cid(bad_cid)


@pytest.mark.anyio
async def test_get_container_elements_resolves_module_and_collision_hint() -> None:
    module_row = {
        "container_id": "image-pixel",
        "container_name": "Image Pixel",
        "container_type": "module",
        "has_macro_collision": True,
        "elements": [
            {
                "path": "image-pixel:00280004",
                "rel_tag": "(0028,0004)",
                "tag_hex": "00280004",
                "requirement_type": "1",
                "keyword": "PhotometricInterpretation",
                "element_name": "Photometric Interpretation",
                "description": "Specifies the intended interpretation of the pixel data.",
                "link_to_standard": "https://dicom.nema.org/ps3.3#table_C.7-11c",
                "external_reference_urls": ["https://dicom.nema.org/ps3.3#sect_C.7.6.3.1.2"],
            },
            {
                "path": "image-pixel:00280002",
                "rel_tag": "(0028,0002)",
                "tag_hex": "00280002",
                "requirement_type": "1C",
                "keyword": "SamplesPerPixel",
                "element_name": "Samples per Pixel",
                "description": "Required if Window Center (0028,1050) is present.",
                "link_to_standard": "https://dicom.nema.org/ps3.3#table_C.7-11c",
                "external_reference_urls": [],
            },
        ],
    }
    fake_tx = _FakeAsyncTx(batches=[[module_row]])
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_container_elements(" image-pixel ", test_id="  test_container  ")

    assert res.status == STATUS_OK
    assert res.value_type == "list[ElementRequirementSpec]"
    assert "DicomModule" in res.message
    assert "container_type='macro'" in res.message
    assert res.value is not None
    assert [item.path for item in res.value] == ["image-pixel:00280002", "image-pixel:00280004"]

    first, second = res.value
    assert first.tag == "00280002"
    assert first.requirement_type == module_usage["1C"]
    assert first.requirement_type.is_conditional is True
    assert first.conditional_statement == "Required if Window Center (0028,1050) is present."
    assert first.description == "Required if Window Center (0028,1050) is present."
    assert first.structured_condition == ConditionExpr(operator=ConditionOperator.TAG_PRESENT, tag="00281050")

    assert second.tag == "00280004"
    assert second.requirement_type == module_usage["1"]
    assert second.requirement_type.is_required is True
    assert second.conditional_statement is None
    assert second.structured_condition is None
    assert second.external_reference_urls == ("https://dicom.nema.org/ps3.3#sect_C.7.6.3.1.2",)

    assert len(fake_tx.executed_queries) == 1
    query, params = fake_tx.executed_queries[0]
    assert "MATCH (m:DicomModule)" in query
    assert params == {"container_id": "image-pixel", "test_id": "test_container"}


@pytest.mark.anyio
async def test_get_container_elements_falls_back_to_macro_and_honors_container_type() -> None:
    macro_row = {
        "container_id": "pixel-measures",
        "container_name": "Pixel Measures",
        "container_type": "macro",
        "has_macro_collision": False,
        "elements": [
            {
                "path": "pixel-measures:00180050",
                "rel_tag": "(0018,0050)",
                "tag_hex": "00180050",
                "requirement_type": "2C",
                "keyword": "SliceThickness",
                "element_name": "Slice Thickness",
                "description": "Required if spacing is known.",
                "link_to_standard": None,
                "external_reference_urls": None,
            }
        ],
    }
    # Default omits container_type: Module query empty -> falls back to Macro query
    fake_tx = _FakeAsyncTx(batches=[[], [macro_row]])
    svc = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx), settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_container_elements("pixel-measures")
    assert res.status == STATUS_OK
    assert res.value is not None
    assert len(res.value) == 1
    assert res.value[0].requirement_type == module_usage["2C"]
    assert res.value[0].conditional_statement == "Required if spacing is known."
    assert "DicomMacro" in res.message
    assert len(fake_tx.executed_queries) == 2
    assert "MATCH (m:DicomModule)" in fake_tx.executed_queries[0][0]
    assert "MATCH (mc:DicomMacro)" in fake_tx.executed_queries[1][0]

    # Explicit container_type='macro' skips Module query completely
    fake_tx_macro_only = _FakeAsyncTx(batches=[[macro_row]])
    svc_macro = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx_macro_only))
    res_macro = await svc_macro.get_container_elements("pixel-measures", container_type="macro")
    assert res_macro.status == STATUS_OK
    assert len(fake_tx_macro_only.executed_queries) == 1
    assert "MATCH (mc:DicomMacro)" in fake_tx_macro_only.executed_queries[0][0]

    # Explicit container_type='module' does NOT fall back to Macro when missing
    fake_tx_mod_only = _FakeAsyncTx(batches=[[]])
    svc_mod = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx_mod_only))
    res_mod = await svc_mod.get_container_elements("pixel-measures", container_type="module")
    assert res_mod.status == STATUS_NOT_FOUND
    assert res_mod.value is None
    assert "(module)" in res_mod.message
    assert len(fake_tx_mod_only.executed_queries) == 1


@pytest.mark.anyio
async def test_get_container_elements_empty_container_and_error_cases() -> None:
    # Existing container with zero elements returns STATUS_OK and []
    empty_row = {
        "container_id": "empty-mod",
        "container_name": "Empty Mod",
        "container_type": "module",
        "has_macro_collision": False,
        "elements": [],
    }
    svc_empty_elems = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[empty_row]])))
    res_empty_elems = await svc_empty_elems.get_container_elements("empty-mod")
    assert res_empty_elems.status == STATUS_OK
    assert res_empty_elems.value == []

    # Not found in either Module or Macro
    svc_missing = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[], []])))
    res_missing = await svc_missing.get_container_elements("does-not-exist")
    assert res_missing.status == STATUS_NOT_FOUND
    assert res_missing.value is None

    # Blank container_id or invalid container_type -> 400
    res_blank = await svc_missing.get_container_elements("   ")
    assert res_blank.status == STATUS_BAD_REQUEST
    assert res_blank.value is None

    res_bad_type = await svc_missing.get_container_elements("patient", container_type="ciod")
    assert res_bad_type.status == STATUS_BAD_REQUEST
    assert res_bad_type.value is None
    assert "Unsupported container_type" in res_bad_type.message

    # Neo4j failure -> 500
    svc_err = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(error=RuntimeError("neo4j offline")))
    res_err = await svc_err.get_container_elements("patient")
    assert res_err.status == STATUS_INTERNAL_ERROR
    assert res_err.value is None
    assert "neo4j offline" in res_err.message


@pytest.mark.anyio
async def test_get_element_dictionary_entry_exact_and_confidentiality_profile() -> None:
    element_row = {
        "tag_hex": "00100010",
        "tag": "(0010,0010)",
        "keyword": "PatientName",
        "name": "Patient's Name",
        "vr": "PN",
        "vm": "1",
        "is_retired": False,
        "description": "Patient's full legal name.",
        "confidentiality_profile": {
            "attribute_id": "00100010",
            "tag": "(0010,0010)",
            "name": "Patient's Name",
            "std_comp_iod": True,
            "basic_profile": "Z",
            "clean_desc_opt": None,
            "clean_graph_opt": None,
            "clean_struct_cont_opt": None,
            "rtn_dev_id_opt": None,
            "rtn_inst_id_opt": None,
            "rtn_long_full_dates_opt": None,
            "rtn_long_modif_dates_opt": None,
            "rtn_pat_chars_opt": "K",
            "rtn_safe_priv_opt": None,
            "rtn_uids_opt": None,
        },
        "defining_modules": [
            {"module_id": "patient-summary", "module_name": "Patient Summary", "is_retired": True},
            {"module_id": "patient", "module_name": "Patient", "is_retired": False},
        ],
    }
    fake_tx = _FakeAsyncTx(batches=[[element_row]])
    svc = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx), settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_element_dictionary_entry(" (0010,0010) ", test_id="  test_elem  ")

    assert res.status == STATUS_OK
    assert res.value_type == "ElementDictionaryEntry"
    assert res.value is not None
    assert res.value.tag == "00100010"
    assert res.value.formatted_tag == "(0010,0010)"
    assert res.value.keyword == "PatientName"
    assert res.value.name == "Patient's Name"
    assert res.value.allowed_vrs == ("PN",)
    assert res.value.vm_spec == "1"
    assert res.value.is_retired is False
    assert res.value.ps315_confidentiality_basic is True
    assert res.value.confidentiality_profile is not None
    assert res.value.confidentiality_profile.basic_profile == "Z"
    assert res.value.confidentiality_profile.rtn_pat_chars_opt == "K"
    assert res.value.confidentiality_profile.std_comp_iod is True
    assert res.value.defining_modules == (
        DefiningModuleRef(module_id="patient", module_name="Patient", is_retired=False),
        DefiningModuleRef(module_id="patient-summary", module_name="Patient Summary", is_retired=True),
    )

    assert len(fake_tx.executed_queries) == 1
    query, params = fake_tx.executed_queries[0]
    assert "(m:DicomModule)-[u:USES_ELEMENT]->(e)" in query
    assert "coalesce(m.is_retired, false)" in query
    assert "u.test_id" in query
    assert "m.test_id" in query
    assert params == {"tag_hex": "00100010", "test_id": "test_elem"}


@pytest.mark.anyio
async def test_get_element_dictionary_entry_composite_vr_repeating_and_curve_wildcard() -> None:
    # Exact lookup misses -> repeating group query returns two patterns, most-specific wins
    # Plus tag starts with '50' and has no direct edge -> 50XXXXXX wildcard profile lookup
    repeating_rows = [
        {
            "tag_hex": "50XXXXXX",
            "tag": "(50xx,xxxx)",
            "keyword": "",
            "name": "Generic Curve",
            "vr": "OB or OW",
            "vm": "1",
            "is_retired": True,
            "description": "",
            "confidentiality_profile": None,
            "defining_modules": [],
        },
        {
            "tag_hex": "50XX0010",
            "tag": "(50xx,0010)",
            "keyword": "NumberOfPoints",
            "name": "Number of Points",
            "vr": "US or SS",
            "vm": "1",
            "is_retired": True,
            "description": "",
            "confidentiality_profile": None,
            "defining_modules": [
                {"module_id": "curve", "module_name": "Curve", "is_retired": True},
            ],
        },
    ]
    curve_wildcard_rows = [
        {
            "confidentiality_profile": {
                "attribute_id": "50XXXXXX",
                "tag": "(50xx,xxxx)",
                "name": "Curve Data",
                "std_comp_iod": False,
                "basic_profile": "X",
            }
        }
    ]
    fake_tx = _FakeAsyncTx(batches=[[], repeating_rows, curve_wildcard_rows])
    svc = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx))

    res = await svc.get_element_dictionary_entry("50020010")

    assert res.status == STATUS_OK
    assert res.value is not None
    assert res.value.tag == "50XX0010"
    assert res.value.keyword == "NumberOfPoints"
    assert res.value.allowed_vrs == ("US", "SS")
    assert res.value.is_retired is True
    assert res.value.ps315_confidentiality_basic is True
    assert res.value.confidentiality_profile is not None
    assert res.value.confidentiality_profile.attribute_id == "50XXXXXX"
    assert res.value.confidentiality_profile.basic_profile == "X"
    assert res.value.defining_modules == (DefiningModuleRef(module_id="curve", module_name="Curve", is_retired=True),)
    assert "repeating-group pattern" in res.message
    assert len(fake_tx.executed_queries) == 3
    rep_query, _ = fake_tx.executed_queries[1]
    assert "(m:DicomModule)-[u:USES_ELEMENT]->(e)" in rep_query
    assert "coalesce(m.is_retired, false)" in rep_query


@pytest.mark.anyio
async def test_get_element_dictionary_entry_without_defining_modules_defaults_empty() -> None:
    element_row = {
        "tag_hex": "00180050",
        "tag": "(0018,0050)",
        "keyword": "SliceThickness",
        "name": "Slice Thickness",
        "vr": "DS",
        "vm": "1",
        "is_retired": False,
        "description": "",
        "confidentiality_profile": None,
        "defining_modules": [],
    }
    svc = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[element_row]])))

    res = await svc.get_element_dictionary_entry("00180050")
    assert res.status == STATUS_OK
    assert res.value is not None
    assert res.value.defining_modules == ()


@pytest.mark.anyio
async def test_get_element_dictionary_entry_resolves_enumerated_values_and_defined_terms() -> None:
    # Query-time fallback from usage_descriptions when persisted arrays are empty
    sex_row = {
        "tag_hex": "00100040",
        "tag": "(0010,0040)",
        "keyword": "PatientSex",
        "name": "Patient's Sex",
        "vr": "CS",
        "vm": "1",
        "is_retired": False,
        "description": "",
        "enumerated_values": [],
        "defined_terms": [],
        "confidentiality_profile": None,
        "defining_modules": [{"module_id": "patient", "module_name": "Patient", "is_retired": False}],
        "usage_descriptions": [
            "Sex of the named Patient.\nEnumerated Values:\nM\nmale\nF\nfemale\nO\nother",
        ],
    }
    svc_sex = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[sex_row]])))
    res_sex = await svc_sex.get_element_dictionary_entry("00100040")
    assert res_sex.status == STATUS_OK
    assert res_sex.value is not None
    assert res_sex.value.enumerated_values == ("M", "F", "O")
    assert res_sex.value.defined_terms == ()

    # Persisted arrays on DicomElement take precedence directly
    persisted_row = {
        "tag_hex": "00180021",
        "tag": "(0018,0021)",
        "keyword": "SequenceVariant",
        "name": "Sequence Variant",
        "vr": "CS",
        "vm": "1-n",
        "is_retired": False,
        "description": "",
        "enumerated_values": [],
        "defined_terms": ["SK", "MTC", "NONE"],
        "confidentiality_profile": None,
        "defining_modules": [],
        "usage_descriptions": [],
    }
    svc_sv = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[persisted_row]])))
    res_sv = await svc_sv.get_element_dictionary_entry("00180021")
    assert res_sv.status == STATUS_OK
    assert res_sv.value is not None
    assert res_sv.value.enumerated_values == ()
    assert res_sv.value.defined_terms == ("SK", "MTC", "NONE")


def test_build_defining_modules_deduplicates_sorts_and_normalizes() -> None:
    assert _build_defining_modules(None) == ()
    assert _build_defining_modules([]) == ()

    refs = _build_defining_modules(
        [
            None,  # type: ignore[list-item]
            {"module_id": "   ", "module_name": "Blank ID", "is_retired": False},
            {"module_id": "study", "module_name": None},
            {"module_id": "patient", "module_name": "Patient", "is_retired": False},
            {"module_id": "patient", "module_name": "Patient Duplicate", "is_retired": True},
            {"module_id": "general-image", "module_name": " General Image ", "is_retired": None},
        ]
    )

    assert refs == (
        DefiningModuleRef(module_id="general-image", module_name="General Image", is_retired=False),
        DefiningModuleRef(module_id="patient", module_name="Patient", is_retired=True),
        DefiningModuleRef(module_id="study", module_name="study", is_retired=False),
    )


@pytest.mark.anyio
async def test_get_element_dictionary_entry_not_found_and_validation_errors() -> None:
    # Exact and repeating lookups both empty -> 404
    svc_empty = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[], []])))
    res_missing = await svc_empty.get_element_dictionary_entry("FFFFFFFF")
    assert res_missing.status == STATUS_NOT_FOUND
    assert res_missing.value is None

    # Blank tag -> 400
    res_blank = await svc_empty.get_element_dictionary_entry("   ")
    assert res_blank.status == STATUS_BAD_REQUEST
    assert res_blank.value is None

    # Malformed tag / keyword (no fallback allowed) -> 400
    res_keyword = await svc_empty.get_element_dictionary_entry("SliceThickness")
    assert res_keyword.status == STATUS_BAD_REQUEST
    assert res_keyword.value is None
    assert "Invalid DICOM tag hex identifier" in res_keyword.message

    # Neo4j error -> 500
    svc_err = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(error=RuntimeError("timeout")))
    res_err = await svc_err.get_element_dictionary_entry("00180050")
    assert res_err.status == STATUS_INTERNAL_ERROR
    assert res_err.value is None
    assert "timeout" in res_err.message


@pytest.mark.anyio
async def test_get_context_group_resolves_concepts_and_handles_errors() -> None:
    cg_row = {
        "cid": "29",
        "name": "Acquisition Modality",
        "is_extensible": True,
        "concepts": [
            {"coding_scheme_designator": "DCM", "code_value": "CT", "code_meaning": "Computed Tomography"},
            {"coding_scheme_designator": "DCM", "code_value": "MR", "code_meaning": "Magnetic Resonance"},
            {"coding_scheme_designator": "", "code_value": "IGNORED", "code_meaning": None},
        ],
    }
    fake_tx = _FakeAsyncTx(batches=[[cg_row]])
    svc = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(fake_tx), settings=make_test_settings(DEV_MODE=True))

    res = await svc.get_context_group("  CID 29  ", test_id=" test_cid ")

    assert res.status == STATUS_OK
    assert res.value_type == "ContextGroupSpecification"
    assert res.value is not None
    assert res.value.cid == "29"
    assert res.value.name == "Acquisition Modality"
    assert res.value.is_extensible is True
    assert res.value.concepts == frozenset({("DCM", "CT"), ("DCM", "MR")})
    assert fake_tx.executed_queries[0][1] == {"cid": "29", "test_id": "test_cid"}

    # Empty concept list is valid and returns STATUS_OK with empty frozenset
    empty_cg_row = {"cid": "999", "name": "Empty Group", "is_extensible": False, "concepts": []}
    svc_empty_cg = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[empty_cg_row]])))
    res_empty_cg = await svc_empty_cg.get_context_group("cid-999")
    assert res_empty_cg.status == STATUS_OK
    assert res_empty_cg.value is not None
    assert res_empty_cg.value.is_extensible is False
    assert res_empty_cg.value.concepts == frozenset()

    # Not found -> 404
    svc_missing = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(_FakeAsyncTx(batches=[[]])))
    res_missing = await svc_missing.get_context_group("29")
    assert res_missing.status == STATUS_NOT_FOUND
    assert res_missing.value is None

    # Invalid / blank CID -> 400
    res_blank = await svc_missing.get_context_group("   ")
    assert res_blank.status == STATUS_BAD_REQUEST
    assert res_blank.value is None

    res_invalid = await svc_missing.get_context_group("CID !!!")
    assert res_invalid.status == STATUS_BAD_REQUEST
    assert res_invalid.value is None

    # Neo4j failure -> 500
    svc_err = DicomDictionaryService(neo4j=_FakeReadNeo4jClient(error=RuntimeError("db unreachable")))
    res_err = await svc_err.get_context_group("29")
    assert res_err.status == STATUS_INTERNAL_ERROR
    assert res_err.value is None
    assert "db unreachable" in res_err.message
