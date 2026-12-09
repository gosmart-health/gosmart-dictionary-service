"""Unit tests for the DICOM dictionary REST API v1 endpoint stubs."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from models.dictionary import (
    CiodSpecification,
    ContextGroupSpecification,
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


@pytest.mark.parametrize(
    ("path", "expected_method"),
    [
        ("/api/v1/dicom/containers/patient/elements", "get_container_elements"),
        ("/api/v1/dicom/elements/00180050", "get_element_dictionary_entry"),
        ("/api/v1/dicom/context-groups/29", "get_context_group"),
    ],
)
def test_dicom_stub_endpoints_return_501(client: TestClient, path: str, expected_method: str) -> None:
    response = client.get(path)
    assert response.status_code == 501
    payload = response.json()
    assert "not yet implemented" in payload["detail"].lower()
    assert expected_method in payload["detail"]


def test_dicom_endpoints_delegate_404_and_200_to_service(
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

    # Not-found results map to 404 Not Found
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
    monkeypatch.setattr(DicomDictionaryService, "get_container_elements", AsyncMock(return_value=None))
    monkeypatch.setattr(DicomDictionaryService, "get_element_dictionary_entry", AsyncMock(return_value=None))
    monkeypatch.setattr(DicomDictionaryService, "get_context_group", AsyncMock(return_value=None))

    not_found_ciod = client.get("/api/v1/dicom/ciods/1.2.3.4")
    assert not_found_ciod.status_code == 404
    assert "1.2.3.4" in not_found_ciod.json()["detail"]
    assert client.get("/api/v1/dicom/containers/unknown/elements").status_code == 404
    assert client.get("/api/v1/dicom/elements/FFFFFFFF").status_code == 404
    assert client.get("/api/v1/dicom/context-groups/9999").status_code == 404

    # Ambiguous or invalid CIOD query maps to 400 Bad Request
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
    ambiguous_resp = client.get("/api/v1/dicom/ciods/CT")
    assert ambiguous_resp.status_code == 400
    assert "Ambiguous" in ambiguous_resp.json()["detail"]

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
    err_resp = client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2")
    assert err_resp.status_code == 500
    assert "Neo4j query failed" in err_resp.json()["detail"]

    # Populated DTOs serialize cleanly with HTTP 200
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
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_container_elements",
        AsyncMock(
            return_value=[
                ElementRequirementSpec(path="00180050", tag="00180050", requirement_type="2"),
            ]
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_element_dictionary_entry",
        AsyncMock(
            return_value=ElementDictionaryEntry(
                tag="00180050",
                keyword="SliceThickness",
                allowed_vrs=("DS",),
                vm_spec="1",
            )
        ),
    )
    monkeypatch.setattr(
        DicomDictionaryService,
        "get_context_group",
        AsyncMock(
            return_value=ContextGroupSpecification(
                cid="29",
                name="Acquisition Modality",
                is_extensible=True,
                concepts=frozenset({("DCM", "CT")}),
            )
        ),
    )

    assert client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2").json()["ciod_id"] == "ct-image"
    assert client.get("/api/v1/dicom/containers/patient/elements").json()[0]["tag"] == "00180050"
    assert client.get("/api/v1/dicom/elements/00180050").json()["keyword"] == "SliceThickness"
    assert client.get("/api/v1/dicom/context-groups/29").json()["cid"] == "29"


def test_dicom_stub_endpoints_allow_optional_authentication(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unrecognized or invalid credentials fall back to anonymous via get_optional_user
    monkeypatch.setattr(UserService, "authenticate_api_key", AsyncMock(return_value=None))
    unauth_resp = client.get("/api/v1/dicom/elements/00180050", headers={"X-API-Key": "gs_dict_invalid"})
    assert unauth_resp.status_code == 501

    # Valid API key also passes cleanly without failing auth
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
            }
        ),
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


def test_dicom_stubs_publish_shared_models_in_openapi(client: TestClient) -> None:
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

    implemented_paths = {"/api/v1/dicom/health", "/api/v1/dicom/ciods/{sop_class_uid}"}
    for path in expected_paths:
        get_op = spec["paths"][path]["get"]
        assert "DICOM Dictionary" in get_op["tags"]
        assert "200" in get_op["responses"]
        if path not in implemented_paths:
            assert "404" in get_op["responses"]
            assert "501" in get_op["responses"]
        else:
            assert "501" not in get_op["responses"]
            if path == "/api/v1/dicom/ciods/{sop_class_uid}":
                assert "400" in get_op["responses"]
                assert "404" in get_op["responses"]

    schemas = spec["components"]["schemas"]
    for model_name in (
        "DictionaryServiceStatus",
        "CiodSpecification",
        "ElementRequirementSpec",
        "ElementDictionaryEntry",
        "ContextGroupSpecification",
    ):
        assert model_name in schemas


def test_existing_system_health_endpoint_unchanged(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "HEALTHY"
    assert "services" in payload
    assert "db_connection_uri" in payload
