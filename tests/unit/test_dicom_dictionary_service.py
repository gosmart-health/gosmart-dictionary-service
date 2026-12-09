"""Unit tests for DicomDictionaryService health checks, stubs, and Neo4jClient.read_transaction."""

from __future__ import annotations

from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock

import pytest
from models.dictionary import module_usage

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
    _build_node_count_query,
    _is_dicom_uid,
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
    fake_tx = _FakeAsyncTx(rows)
    fake_neo4j = _FakeReadNeo4jClient(fake_tx)
    svc = DicomDictionaryService(neo4j=fake_neo4j, settings=make_test_settings(DEV_MODE=True))

    status = await svc.get_health(test_id="  test_health_ok  ")

    assert status.available is True
    assert status.dictionary_version == "unknown"
    assert status.detail is None
    assert len(fake_neo4j.read_calls) == 1
    assert len(fake_tx.executed_queries) == 1

    query, params = fake_tx.executed_queries[0]
    assert params == {"test_id": "test_health_ok"}
    for label in _REQUIRED_DICOM_NODE_LABELS:
        assert f"MATCH (n:{label})" in query
        assert f"RETURN '{label}' AS label, count(n) AS count" in query
    assert "DicomCIOD" in query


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
                "conditional_statement": "Required if present",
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
                "usage": "U",
                "module_type": None,
                "conditional_statement": None,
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
    assert res.value.modules[1].usage == module_usage["M"]
    assert [fgm.macro_id for fgm in res.value.func_group_macros] == ["frame-content", "pixel-measures"]
    assert res.value.func_group_macros[0].scope == "SHARED_OR_PER_FRAME"
    assert res.value.func_group_macros[1].scope == "Multi-frame"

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


@pytest.mark.anyio
async def test_dicom_dictionary_service_remaining_stubs_raise_not_implemented() -> None:
    svc = DicomDictionaryService(settings=make_test_settings(DEV_MODE=True))

    with pytest.raises(NotImplementedError, match="DicomDictionaryService.get_container_elements"):
        await svc.get_container_elements("patient")

    with pytest.raises(NotImplementedError, match="DicomDictionaryService.get_element_dictionary_entry"):
        await svc.get_element_dictionary_entry("00180050")

    with pytest.raises(NotImplementedError, match="DicomDictionaryService.get_context_group"):
        await svc.get_context_group("29")
