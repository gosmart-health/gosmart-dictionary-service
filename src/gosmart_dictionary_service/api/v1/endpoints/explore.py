"""REST API endpoint for unmetered Ontology & Dictionary Graph neighborhood traversal."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from gosmart_dictionary_service.core.auth_dependency import get_current_user
from gosmart_dictionary_service.model.search import EntityNeighborhood
from gosmart_dictionary_service.service.search_service import search_service

router = APIRouter(prefix="/explore", tags=["Ontology Explorer"])

_NEIGHBORHOOD_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: {
        "description": "Missing lookup identifier (supply either 'id' or 'code')",
    },
    status.HTTP_404_NOT_FOUND: {
        "description": "Requested Clinical Concept or DICOM entity was not found",
    },
    status.HTTP_503_SERVICE_UNAVAILABLE: {
        "description": "Neo4j dictionary backend unavailable",
    },
}


@router.get(
    "/neighborhood",
    response_model=EntityNeighborhood,
    responses=_NEIGHBORHOOD_RESPONSES,
)
async def get_entity_neighborhood(
    id: Optional[str] = Query(default=None, description="Deterministic UUIDv5 node id"),
    entity_type: Optional[str] = Query(
        default=None, description="Optional Neo4j entity label (e.g. Concept, DicomCIOD)"
    ),
    vocab: Optional[str] = Query(default=None, description="Optional clinical vocabulary id (e.g. SNOMED, LOINC)"),
    code: Optional[str] = Query(default=None, description="Canonical code, DICOM tag, slug, or SOP Class UID"),
    related_limit: int = Query(
        default=50,
        ge=1,
        le=100,
        description="Maximum number of 1-hop/2-hop related neighbors to return",
    ),
    _current_user: Dict[str, Any] = Depends(get_current_user),
) -> EntityNeighborhood:
    """Return an entity and its 1-hop/2-hop ontology graph neighborhood (unmetered)."""
    has_id = bool(id and id.strip())
    has_code = bool(code and code.strip())
    if not has_id and not has_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either 'id' or 'code' query parameter to inspect an entity neighborhood.",
        )

    try:
        neighborhood = await search_service.inspect_entity(
            node_id=id,
            entity_type=entity_type,
            vocabulary_id=vocab,
            code=code,
            related_limit=related_limit,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Unable to inspect entity from Neo4j: {exc}",
        ) from exc

    if neighborhood is None:
        target = (code or id or "entity").strip()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dictionary entity '{target}' was not found in the active Neo4j database.",
        )

    return neighborhood
