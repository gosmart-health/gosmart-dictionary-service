"""Unit tests for the DICOM dictionary REST API v1 endpoint stubs."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from gosmart_dictionary_service.service.user_service import UserService


@pytest.mark.parametrize(
    ("path", "expected_fragment"),
    [
        ("/api/v1/dicom/health", "/api/v1/dicom/health"),
        ("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.5.1.4.1.1.2"),
        ("/api/v1/dicom/containers/patient/elements", "patient"),
        ("/api/v1/dicom/elements/00180050", "00180050"),
        ("/api/v1/dicom/context-groups/29", "29"),
    ],
)
def test_dicom_stub_endpoints_return_501(client: TestClient, path: str, expected_fragment: str) -> None:
    response = client.get(path)
    assert response.status_code == 501
    payload = response.json()
    assert "not yet implemented" in payload["detail"].lower()
    assert expected_fragment in payload["detail"]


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
    auth_resp = client.get("/api/v1/dicom/ciods/1.2.840.10008.5.1.4.1.1.2", headers={"X-API-Key": "gs_dict_valid"})
    assert auth_resp.status_code == 501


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

    for path in expected_paths:
        get_op = spec["paths"][path]["get"]
        assert "DICOM Dictionary" in get_op["tags"]
        assert "200" in get_op["responses"]
        assert "501" in get_op["responses"]
        if path != "/api/v1/dicom/health":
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
