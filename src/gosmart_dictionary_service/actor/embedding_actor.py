"""Pykka ThreadingActor computing runtime embeddings on a persistent per-actor asyncio loop."""

from __future__ import annotations

import asyncio
from typing import Any, List, Optional

import pykka
from pydantic import ValidationError

from gosmart_dictionary_service.actor.pool import dispatch_actor_message
from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.model.actor_message import EmbedTextsMessage
from gosmart_dictionary_service.model.embedding import EmbeddingCache
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_OK,
    Result,
)
from gosmart_dictionary_service.service.embedding_service import EmbeddingService

logger = get_logger("gosmart_ds.actor.embedding")


class EmbeddingActor(pykka.ThreadingActor):
    """Worker actor computing L2-normalized vectors via Genkit on a dedicated event loop."""

    def __init__(
        self,
        *,
        settings: Optional[Settings] = None,
        cache: Optional[EmbeddingCache] = None,
    ) -> None:
        super().__init__()
        self._settings = settings or get_settings()
        self._cache = cache
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._service: Optional[EmbeddingService] = None

    def on_start(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._service = EmbeddingService(settings=self._settings, cache=self._cache)

    def on_stop(self) -> None:
        loop = self._loop
        self._loop = None
        if loop is not None and not loop.is_closed():
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
        try:
            asyncio.set_event_loop(None)
        except Exception:
            pass

    def _ensure_loop_and_service(self) -> tuple[asyncio.AbstractEventLoop, EmbeddingService]:
        loop = self._loop
        if loop is None or loop.is_closed():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
        svc = self._service
        if svc is None:
            svc = EmbeddingService(settings=self._settings, cache=self._cache)
            self._service = svc
        return loop, svc

    def on_receive(self, message: Any) -> Optional[Result[List[List[float]]]]:
        return dispatch_actor_message(self._handle_message, message)

    def _handle_message(self, message: Any) -> Result[List[List[float]]]:
        try:
            if isinstance(message, EmbedTextsMessage):
                req = message
            elif isinstance(message, dict):
                req = EmbedTextsMessage.model_validate(message)
            else:
                return Result(
                    status=STATUS_BAD_REQUEST,
                    message=f"Unsupported message type for EmbeddingActor: {type(message).__name__}",
                    value_type="list[list[float]]",
                    value=None,
                )
        except ValidationError as exc:
            logger.warning("embedding_actor_invalid_message", error=str(exc))
            return Result(
                status=STATUS_BAD_REQUEST,
                message=f"Invalid EmbedTextsMessage: {exc}",
                value_type="list[list[float]]",
                value=None,
            )

        try:
            loop, svc = self._ensure_loop_and_service()
            vectors = loop.run_until_complete(
                svc.compute_vectors(
                    req.texts,
                    req.config,
                    task_type=req.task_type,
                    titles=req.titles,
                    use_cache=req.use_cache,
                )
            )
            return Result(
                status=STATUS_OK,
                message=f"Computed {len(vectors)} embedding vector(s).",
                value_type="list[list[float]]",
                value=vectors,
            )
        except Exception as exc:
            logger.warning(
                "embedding_actor_failed",
                provider=req.config.provider,
                model=req.config.model,
                error=str(exc),
            )
            return Result(
                status=STATUS_INTERNAL_ERROR,
                message=f"Embedding computation failed ({exc.__class__.__name__}): {exc}",
                value_type="list[list[float]]",
                value=None,
            )


__all__ = ["EmbeddingActor"]
