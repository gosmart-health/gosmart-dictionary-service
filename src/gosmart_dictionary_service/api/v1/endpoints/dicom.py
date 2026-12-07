"""REST API endpoint stubs for DICOM dictionary specification lookups."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from models.dictionary import (
    CiodSpecification,
    ContextGroupSpecification,
    DictionaryServiceStatus,
    ElementDictionaryEntry,
    ElementRequirementSpec,
)

from gosmart_dictionary_service.core.auth_dependency import get_optional_user

router = APIRouter(prefix="/dicom", tags=["DICOM Dictionary"])

_STUB_ONLY_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_501_NOT_IMPLEMENTED: {
        "description": "DICOM dictionary endpoint stub is not yet implemented",
    },
}

_RESOURCE_OPENAPI_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Requested DICOM specification resource was not found",
    },
    **_STUB_ONLY_RESPONSES,
}


@router.get(
    "/health",
    response_model=DictionaryServiceStatus,
    responses=_STUB_ONLY_RESPONSES,
)
async def get_dicom_health(
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> DictionaryServiceStatus:
    """Return DICOM dictionary availability and active standard edition metadata."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="GET /api/v1/dicom/health is not yet implemented.",
    )


@router.get(
    "/ciods/{sop_class_uid}",
    response_model=CiodSpecification,
    responses=_RESOURCE_OPENAPI_RESPONSES,
)
async def get_ciod_specification(
    sop_class_uid: str = Path(
        ...,
        description="DICOM SOP Class UID (e.g. '1.2.840.10008.5.1.4.1.1.2')",
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> CiodSpecification:
    """Resolve a SOP Class UID to its Composite IOD, Modules, and Functional Group Macros."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=f"GET /api/v1/dicom/ciods/{sop_class_uid} is not yet implemented.",
    )


@router.get(
    "/containers/{container_id}/elements",
    response_model=list[ElementRequirementSpec],
    responses=_RESOURCE_OPENAPI_RESPONSES,
)
async def get_container_elements(
    container_id: str = Path(
        ...,
        description="DICOM Module or Macro container identifier (e.g. 'patient', 'ct-image')",
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> list[ElementRequirementSpec]:
    """Return attribute requirement rules for a DICOM Module or Macro container."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=f"GET /api/v1/dicom/containers/{container_id}/elements is not yet implemented.",
    )


@router.get(
    "/elements/{tag}",
    response_model=ElementDictionaryEntry,
    responses=_RESOURCE_OPENAPI_RESPONSES,
)
async def get_element_dictionary_entry(
    tag: str = Path(
        ...,
        description="DICOM Data Element tag (e.g. '00180050' or '(0018,0050)')",
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> ElementDictionaryEntry:
    """Return normative PS3.6 Data Element metadata and PS3.15 confidentiality flags for a tag."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=f"GET /api/v1/dicom/elements/{tag} is not yet implemented.",
    )


@router.get(
    "/context-groups/{cid}",
    response_model=ContextGroupSpecification,
    responses=_RESOURCE_OPENAPI_RESPONSES,
)
async def get_context_group(
    cid: str = Path(
        ...,
        description="DICOM PS3.16 Context Group identifier (e.g. 'CID 29' or '29')",
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> ContextGroupSpecification:
    """Return normative PS3.16 coded concepts and extensibility for a Context Group (CID)."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=f"GET /api/v1/dicom/context-groups/{cid} is not yet implemented.",
    )
