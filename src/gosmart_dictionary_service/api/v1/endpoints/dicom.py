"""REST API endpoints for DICOM dictionary specification lookups."""

from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from models.dictionary import (
    CiodSpecification,
    ContextGroupSpecification,
    DictionaryServiceStatus,
    ElementDictionaryEntry,
    ElementRequirementSpec,
)

from gosmart_dictionary_service.core.auth_dependency import get_optional_user
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_NOT_FOUND,
    STATUS_OK,
    Result,
)
from gosmart_dictionary_service.service.DicomDictionaryService import dicom_dictionary_service

router = APIRouter(prefix="/dicom", tags=["DICOM Dictionary"])

_CIOD_OPENAPI_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: {
        "description": "Invalid or ambiguous DICOM CIOD query",
    },
    status.HTTP_404_NOT_FOUND: {
        "description": "Requested DICOM CIOD or SOP Class specification was not found",
    },
    status.HTTP_500_INTERNAL_SERVER_ERROR: {
        "description": "Unexpected Neo4j query failure while resolving CIOD specification",
    },
}

_RESOURCE_OPENAPI_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: {
        "description": "Invalid DICOM specification query parameter",
    },
    status.HTTP_404_NOT_FOUND: {
        "description": "Requested DICOM specification resource was not found",
    },
    status.HTTP_500_INTERNAL_SERVER_ERROR: {
        "description": "Unexpected Neo4j query failure while resolving DICOM specification",
    },
}


def _unwrap_result[T](result: Result[Optional[T]]) -> T:
    """Translate a service ``Result`` envelope into a FastAPI payload or ``HTTPException``."""
    if result.status == STATUS_OK and result.value is not None:
        return result.value
    if result.status == STATUS_NOT_FOUND or (result.status == STATUS_OK and result.value is None):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.message,
        )
    if result.status == STATUS_BAD_REQUEST:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.message,
        )
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=result.message,
    )


@router.get(
    "/health",
    response_model=DictionaryServiceStatus,
)
async def get_dicom_health(
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> DictionaryServiceStatus:
    """Return DICOM dictionary availability and active standard edition metadata."""
    return await dicom_dictionary_service.get_health()


@router.get(
    "/ciods/{sop_class_uid}",
    response_model=CiodSpecification,
    responses=_CIOD_OPENAPI_RESPONSES,
)
async def get_ciod_specification(
    sop_class_uid: str = Path(
        ...,
        description="DICOM SOP Class UID (e.g. '1.2.840.10008.5.1.4.1.1.2') or case-insensitive DicomCIOD name/regex",
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> CiodSpecification:
    """Resolve a SOP Class UID or DicomCIOD name to its Composite IOD, Modules, and Functional Group Macros."""
    return _unwrap_result(await dicom_dictionary_service.get_ciod_specification(sop_class_uid))


@router.get(
    "/containers/{container_id}/elements",
    response_model=list[ElementRequirementSpec],
    responses=_RESOURCE_OPENAPI_RESPONSES,
)
async def get_container_elements(
    container_id: str = Path(
        ...,
        description="DICOM Module or Macro container identifier (e.g. 'patient', 'image-pixel', 'pixel-measures')",
    ),
    container_type: Optional[Literal["module", "macro"]] = Query(
        default=None,
        description=(
            "Optional container kind qualifier ('module' or 'macro'). "
            "When omitted, resolves DicomModule first and falls back to DicomMacro."
        ),
    ),
    _current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> list[ElementRequirementSpec]:
    """Return attribute requirement rules for a DICOM Module or Macro container."""
    return _unwrap_result(
        await dicom_dictionary_service.get_container_elements(
            container_id,
            container_type=container_type,
        )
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
    """Return normative PS3.6 Data Element metadata, PS3.3 defining modules, and PS3.15 confidentiality flags."""
    return _unwrap_result(await dicom_dictionary_service.get_element_dictionary_entry(tag))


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
    return _unwrap_result(await dicom_dictionary_service.get_context_group(cid))
