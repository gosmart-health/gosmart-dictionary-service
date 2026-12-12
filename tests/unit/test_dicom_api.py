"""Unit tests for the DICOM dictionary REST API v1 endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from models.dictionary import (
    CiodSpecification,
    ContextGroupSpecification,
    DefiningModuleRef,
    DictionaryServiceStatus,
    ElementDictionaryEntry,
    ElementRequirementSpec,
)

from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_NOT_FOUND,
    STATUS_OK,
    Result,
)
from gosmart_dictionary_service.service.DicomDictionaryService import DicomDictionaryService
from gosmart_dictionary_service.service.user_service import UserService


def test_dicom_endpoints_delegate_status_codes_and_payloads_to_service(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Health returns 200 DictionaryServiceStatus for healthy and degraded states
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_health",
        AsyncMock(return_value=DictionaryServiceStatus(available=True, dictionary_version="unknown")),
    )
    health_resp = client.get("/api/v1/dicom/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["available"] is True
    assert health_resp.json()["dictionary_version"] == "unknown"
    assert health_resp.json()["detail"] is None

    monkeypatch.setattr(
        DicomDictionaryService,
        "get_health",
        AsyncMock(
            return_value=DictionaryServiceStatus(
                available=False,
                dictionary_version="unknown",
                detail="Empty DICOM dictionary node label(s): DicomCIOD",
            )
        ),
    )
    degraded_resp = client.get("/api/v1/dicom/health")
    assert degraded_resp.status_code == 200
    assert degraded_resp.json()["available"] is False
    assert "DicomCIOD" in degraded_resp.json()["detail"]

    # Not-found results map to 404 Not Found across all 4 lookup endpoints
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_ciod_specification",
        AsyncMock(
            return_value=Result[CiodSpecification](
                status=STATUS_NOT_FOUND,
                message="No DicomSOPClass found for SOP Class UID '1.2.3.4'.",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_container_elements",
        AsyncMock(
            return_value=Result[list[ElementRequirementSpec]](
                status=STATUS_NOT_FOUND,
                message="No DICOM container found for identifier 'unknown'.",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_element_dictionary_entry",
        AsyncMock(
            return_value=Result[ElementDictionaryEntry](
                status=STATUS_NOT_FOUND,
                message="No DicomElement found for tag 'FFFFFFFF'.",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_context_group",
        AsyncMock(
            return_value=Result[ContextGroupSpecification](
                status=STATUS_NOT_FOUND,
                message="No DicomContextGroup found for CID '9999'.",
                value_type="None",
                value=None,
            )
        ),
    )

    not_found_ciod = client.get("/api/v1/dicom/ciods/1.2.3.4")
    assert not_found_ciod.status_code == 404
    assert "1.2.3.4" in not_found_ciod.json()["detail"]

    not_found_container = client.get("/api/v1/dicom/containers/unknown/elements")
    assert not_found_container.status_code == 404
    assert "unknown" in not_found_container.json()["detail"]

    not_found_elem = client.get("/api/v1/dicom/elements/FFFFFFFF")
    assert not_found_elem.status_code == 404
    assert "FFFFFFFF" in not_found_elem.json()["detail"]

    not_found_cg = client.get("/api/v1/dicom/context-groups/9999")
    assert not_found_cg.status_code == 404
    assert "9999" in not_found_cg.json()["detail"]

    # Bad-request results map to 400 Bad Request
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_ciod_specification",
        AsyncMock(
            return_value=Result[CiodSpecification](
                status=STATUS_BAD_REQUEST,
                message="Ambiguous DicomCIOD name 'CT': matched 3 nodes.",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_element_dictionary_entry",
        AsyncMock(
            return_value=Result[ElementDictionaryEntry](
                status=STATUS_BAD_REQUEST,
                message="Invalid DICOM tag hex identifier: 'SliceThickness'",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_context_group",
        AsyncMock(
            return_value=Result[ContextGroupSpecification](
                status=STATUS_BAD_REQUEST,
                message="Invalid DICOM Context Group identifier 'CID !!!'.",
                value_type="None",
                value=None,
            )
        ),
    )
    assert client.get("/api/v1/dicom/ciods/CT").status_code == 400
    assert client.get("/api/v1/dicom/elements/SliceThickness").status_code == 400
    assert client.get("/api/v1/dicom/context-groups/CID%20!!!").status_code == 400
    # Invalid container_type query parameter fails FastAPI Literal validation (422)
    assert client.get("/api/v1/dicom/containers/image-pixel/elements?container_type=ciod").status_code == 422

    # Neo4j internal error maps to 500 Internal Server Error
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_ciod_specification",
        AsyncMock(
            return_value=Result[CiodSpecification](
                status=STATUS_INTERNAL_ERROR,
                message="Neo4j query failed",
                value_type="None",
                value=None,
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_container_elements",
        AsyncMock(
            return_value=Result[list[ElementRequirementSpec]](
                status=STATUS_INTERNAL_ERROR,
                message="Neo4j container error",
                value_type="None",
                value=None,
            )
        ),
    )
    assert client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2").status_code == 500
    assert client.get("/api/v1/dicom/containers/patient/elements").status_code == 500

    # Populated DTOs serialize cleanly with HTTP 200 and forward container_type qualifier
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_ciod_specification",
        AsyncMock(
            return_value=Result[CiodSpecification](
                status=STATUS_OK,
                message="Resolved DicomCIOD 'CT Image'",
                value_type="CiodSpecification",
                value=CiodSpecification(
                    sop_class_uid="1.2.840.10008.5.1.4.1.1.2",
                    ciod_id="ct-image",
                    ciod_name="CT Image",
                ),
            )
        ),
    )
    container_mock = AsyncMock(
        return_value=Result[list[ElementRequirementSpec]](
            status=STATUS_OK,
            message="Resolved 1 element requirement(s)",
            value_type="list[ElementRequirementSpec]",
            value=[
                ElementRequirementSpec(path="pixel-measures:00180050", tag="00180050", requirement_type="2"),
            ],
        )
    )
    monkeypatch.setattr(DicomDictionaryService, "get_container_elements", container_mock)
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_element_dictionary_entry",
        AsyncMock(
            return_value=Result[ElementDictionaryEntry](
                status=STATUS_OK,
                message="Resolved DicomElement 'SliceThickness'",
                value_type="ElementDictionaryEntry",
                value=ElementDictionaryEntry(
                    tag="00180050",
                    keyword="SliceThickness",
                    allowed_vrs=("DS",),
                    vm_spec="1",
                    defining_modules=(
                        DefiningModuleRef(
                            module_id="image-plane",
                            module_name="Image Plane",
                            is_retired=False,
                        ),
                    ),
                ),
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_context_group",
        AsyncMock(
            return_value=Result[ContextGroupSpecification](
                status=STATUS_OK,
                message="Resolved DicomContextGroup 'CID 29'",
                value_type="ContextGroupSpecification",
                value=ContextGroupSpecification(
                    cid="29",
                    name="Acquisition Modality",
                    is_extensible=True,
                    concepts=frozenset({("DCM", "CT")}),
                ),
            )
        ),
    )

    assert client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2").json()["ciod_id"] == "ct-image"

    container_resp = client.get("/api/v1/dicom/containers/image-pixel/elements?container_type=macro")
    assert container_resp.status_code == 200
    assert container_resp.json()[0]["tag"] == "00180050"
    container_mock.assert_awaited_once_with("image-pixel", container_type="macro")

    elem_payload = client.get("/api/v1/dicom/elements/00180050").json()
    assert elem_payload["keyword"] == "SliceThickness"
    assert elem_payload["defining_modules"] == [
        {"module_id": "image-plane", "module_name": "Image Plane", "is_retired": False}
    ]
    assert client.get("/api/v1/dicom/context-groups/29").json()["cid"] == "29"


def test_dicom_endpoints_allow_optional_authentication(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unrecognized or invalid credentials fall back to anonymous via get_optional_user
    monkeypatch.setattr(UserService, "authenticate_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_element_dictionary_entry",
        AsyncMock(
            return_value=Result[ElementDictionaryEntry](
                status=STATUS_OK,
                message="Resolved DicomElement 'SliceThickness'",
                value_type="ElementDictionaryEntry",
                value=ElementDictionaryEntry(
                    tag="00180050",
                    keyword="SliceThickness",
                    allowed_vrs=("DS",),
                    vm_spec="1",
                ),
            )
        ),
    )
    unauth_resp = client.get("/api/v1/dicom/elements/00180050", headers={"X-API-Key": "gs_dict_invalid"})
    assert unauth_resp.status_code == 200
    assert unauth_resp.json()["keyword"] == "SliceThickness"

    # Valid API key also passes cleanly without failing auth or hitting Neo4j
    monkeypatch.setattr(
        UserService,
        "authenticate_api_key",
        AsyncMock(
            return_value={
                "id": "user-123",
                "is_active": True,
                "email_verified": True,
                "tier": "PUBLIC",
                "limit_rate_per_5h": 100,
                "limit_reset_epoch": 9999999999,
            }
        ),
    )
    monkeypatch.setattr(
        UserService,
        "ensure_user_quota_refilled",
        AsyncMock(side_effect=lambda user, **_kw: user),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_ciod_specification",
        AsyncMock(
            return_value=Result[CiodSpecification](
                status=STATUS_OK,
                message="Resolved DicomCIOD 'CT Image'",
                value_type="CiodSpecification",
                value=CiodSpecification(
                    sop_class_uid="1.2.840.10008.5.1.4.1.1.2",
                    ciod_id="ct-image",
                    ciod_name="CT Image",
                ),
            )
        ),
    )
    auth_resp = client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2", headers={"X-API-Key": "gs_dict_valid"})
    assert auth_resp.status_code == 200
    assert auth_resp.json()["ciod_id"] == "ct-image"


def test_dicom_endpoints_publish_shared_models_in_openapi(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()

    expected_paths = {
        "/api/v1/dicom/health",
        "/api/v1/dicom/ciods/{sop_class_uid}",
        "/api/v1/dicom/containers/{container_id}/elements",
        "/api/v1/dicom/elements/{tag}",
        "/api/v1/dicom/context-groups/{cid}",
    }
    assert expected_paths.issubset(spec["paths"].keys())

    for path in expected_paths:
        get_op = spec["paths"][path]["get"]
        assert "DICOM Dictionary" in get_op["tags"]
        assert "200" in get_op["responses"]
        assert "501" not in get_op["responses"]
        if path != "/api/v1/dicom/health":
            assert "400" in get_op["responses"]
            assert "404" in get_op["responses"]
            assert "500" in get_op["responses"]

    container_params = spec["paths"]["/api/v1/dicom/containers/{container_id}/elements"]["get"]["parameters"]
    assert any(p["name"] == "container_type" and p["in"] == "query" for p in container_params)

    schemas = spec["components"]["schemas"]
    for model_name in (
        "DictionaryServiceStatus",
        "CiodSpecification",
        "DefiningModuleRef",
        "ElementRequirementSpec",
        "ElementDictionaryEntry",
        "ContextGroupSpecification",
    ):
        assert model_name in schemas
    assert "defining_modules" in schemas["ElementDictionaryEntry"]["properties"]


def test_existing_system_health_endpoint_unchanged(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "HEALTHY"
    assert "services" in payload
    assert "db_connection_uri" in payload
