"""REST API endpoint for the grounded Dictionary AI Chat assistant."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse

from gosmart_dictionary_service.core.auth_dependency import get_current_user
from gosmart_dictionary_service.service.chat_service import (
    ChatProviderError,
    ChatRequest,
    ChatResponse,
    chat_service,
)
from gosmart_dictionary_service.service.user_service import (
    QuotaExceededError,
    build_rate_limit_headers,
    consume_quota_for_service,
    user_service,
)

router = APIRouter(prefix="/chat", tags=["AI Chat"])

_CHAT_OPENAPI_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Free-tier 5-hour demonstration search/chat quota exceeded",
    }
}


@router.post(
    "",
    response_model=ChatResponse,
    responses=_CHAT_OPENAPI_RESPONSES,
)
async def post_chat_message(
    payload: ChatRequest,
    response: Response,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Any:
    """Answer a terminology/DICOM question using Genkit grounded with Neo4j dictionary retrieval."""
    try:
        quota = await consume_quota_for_service(user_service, current_user)
    except QuotaExceededError as exc:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=exc.to_error_payload(),
            headers=exc.to_headers(),
        )

    for hdr_name, hdr_val in build_rate_limit_headers(quota).items():
        response.headers[hdr_name] = hdr_val

    try:
        chat_resp = await chat_service.chat(payload)
    except ChatProviderError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return chat_resp.model_copy(update={"quota": quota})
