"""Pykka ThreadingActor synthesizing alternate search phrases via Genkit on a persistent loop."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pykka
from genkit import Genkit
from genkit_google_genai import GoogleAI, VertexAI
from genkit_ollama import Ollama
from pydantic import ValidationError

from gosmart_dictionary_service.actor.pool import dispatch_actor_message
from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.model.actor_message import ExpandQueryPhrasesMessage
from gosmart_dictionary_service.model.llm_config import LLM_Config, resolve_provider_api_key
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_OK,
    Result,
)
from gosmart_dictionary_service.nlu.phrase_synthesis import (
    SYNTHESIS_SYSTEM_PROMPT,
    build_llm_generation_config,
    build_synthesis_prompt,
    parse_synthesized_phrases,
)

logger = get_logger("gosmart_ds.actor.llm_expansion")


class LLMExpansionActor(pykka.ThreadingActor):
    """Worker actor running Genkit ``ai.generate`` phrase synthesis on a dedicated event loop."""

    def __init__(
        self,
        *,
        settings: Optional[Settings] = None,
        system_prompt: str = SYNTHESIS_SYSTEM_PROMPT,
    ) -> None:
        super().__init__()
        self._settings = settings or get_settings()
        self._system_prompt = system_prompt
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._genkit_clients: Dict[Tuple[Any, ...], Genkit] = {}

    def on_start(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

    def on_stop(self) -> None:
        loop = self._loop
        self._loop = None
        self._genkit_clients.clear()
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

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        if loop is None or loop.is_closed():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
        return loop

    def _get_or_create_genkit_client(self, config: LLM_Config) -> Tuple[Genkit, str]:
        provider = config.provider.strip().lower()
        resolved_key = resolve_provider_api_key(config, self._settings)
        project_id = config.project_id or self._settings.VERTEX_AI_PROJECT_ID
        location = config.location or self._settings.VERTEX_AI_LOCATION
        fingerprint = config.client_fingerprint(resolved_api_key=resolved_key, fallback_project_id=project_id)

        ai = self._genkit_clients.get(fingerprint)
        if ai is None:
            if provider == "ollama":
                plugin: Any = Ollama(base_url=config.url or None)
            elif provider in {"googleai", "gemini"}:
                plugin = GoogleAI(api_key=resolved_key or None)
            elif provider == "vertexai":
                plugin = VertexAI(
                    api_key=resolved_key or None,
                    project=project_id,
                    location=location,
                )
            else:
                raise ValueError(f"Unsupported NLU inference provider '{provider}'.")
            ai = Genkit(plugins=[plugin])
            self._genkit_clients[fingerprint] = ai

        if provider == "ollama":
            model_ref = config.model if config.model.startswith("ollama/") else f"ollama/{config.model}"
        elif provider in {"googleai", "gemini"}:
            model_ref = f"googleai/{config.model.removeprefix('googleai/')}"
        elif provider == "vertexai":
            model_ref = f"vertexai/{config.model.removeprefix('vertexai/')}"
        else:
            raise ValueError(f"Unsupported NLU inference provider '{provider}'.")

        return ai, model_ref

    def on_receive(self, message: Any) -> Optional[Result[List[str]]]:
        return dispatch_actor_message(self._handle_message, message)

    def _handle_message(self, message: Any) -> Result[List[str]]:
        try:
            if isinstance(message, ExpandQueryPhrasesMessage):
                req = message
            elif isinstance(message, dict):
                req = ExpandQueryPhrasesMessage.model_validate(message)
            else:
                return Result(
                    status=STATUS_BAD_REQUEST,
                    message=f"Unsupported message type for LLMExpansionActor: {type(message).__name__}",
                    value_type="list[str]",
                    value=None,
                )
        except ValidationError as exc:
            logger.warning("llm_expansion_actor_invalid_message", error=str(exc))
            return Result(
                status=STATUS_BAD_REQUEST,
                message=f"Invalid ExpandQueryPhrasesMessage: {exc}",
                value_type="list[str]",
                value=None,
            )

        if req.max_phrases <= 0:
            return Result(status=STATUS_OK, message="No alternate phrases requested.", value_type="list[str]", value=[])

        try:
            loop = self._ensure_loop()
            ai, model_ref = self._get_or_create_genkit_client(req.config)
            prompt = build_synthesis_prompt(
                seed_query=req.seed_query,
                context_notes=req.context_notes,
                max_phrases=req.max_phrases,
            )
            gen_cfg = build_llm_generation_config(req.config.extra_config)
            response = loop.run_until_complete(
                ai.generate(
                    model=model_ref,
                    system=self._system_prompt,
                    prompt=prompt,
                    config=gen_cfg,
                )
            )
            text = (getattr(response, "text", None) or "").strip()
            phrases = parse_synthesized_phrases(
                text,
                exclude=[req.raw_query, req.normalized_query, req.seed_query],
                max_phrases=req.max_phrases,
            )
            return Result(
                status=STATUS_OK,
                message=f"Synthesized {len(phrases)} alternate phrase(s).",
                value_type="list[str]",
                value=phrases,
            )
        except Exception as exc:
            logger.warning(
                "llm_expansion_actor_failed",
                provider=req.config.provider,
                model=req.config.model,
                error=str(exc),
            )
            return Result(
                status=STATUS_INTERNAL_ERROR,
                message=f"LLM phrase synthesis failed ({exc.__class__.__name__}): {exc}",
                value_type="list[str]",
                value=None,
            )


__all__ = ["LLMExpansionActor"]
