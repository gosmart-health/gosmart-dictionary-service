"""Bounded Pykka actor pools, non-blocking asyncio bridge, and shared search actor runtime."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Dict, Generic, List, Optional, TypeVar

import pykka

from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.actor_message import (
    EmbedTextsMessage,
    ExpandQueryPhrasesMessage,
    GraphQueryMessage,
)
from gosmart_dictionary_service.model.embedding import EmbeddingCache, EmbeddingTaskType
from gosmart_dictionary_service.model.llm_config import LLM_Config
from gosmart_dictionary_service.model.result import STATUS_OK, Result

logger = get_logger("gosmart_ds.actor.pool")

_T = TypeVar("_T")


@dataclass(frozen=True)
class AsyncActorRequest:
    """Internal ``tell()`` envelope bridging a Pykka worker reply onto an asyncio Future."""

    payload: Any
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[Any]


def _set_future_result(future: asyncio.Future[Any], value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _set_future_exception(future: asyncio.Future[Any], exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


def dispatch_actor_message(handler: Callable[[Any], _T], message: Any) -> Optional[_T]:
    """Execute ``handler`` for either direct ``ask()`` messages or ``AsyncActorRequest`` envelopes."""
    if isinstance(message, AsyncActorRequest):
        try:
            reply = handler(message.payload)
        except BaseException as exc:
            if not message.loop.is_closed():
                message.loop.call_soon_threadsafe(_set_future_exception, message.future, exc)
            return None
        if not message.loop.is_closed():
            message.loop.call_soon_threadsafe(_set_future_result, message.future, reply)
        return None
    return handler(message)


class ActorPool(Generic[_T]):
    """Fixed-size round-robin pool of ``pykka.ActorRef`` workers with non-blocking ``ask_async``."""

    def __init__(
        self,
        *,
        name: str,
        size: int,
        actor_factory: Callable[[], pykka.ActorRef[Any]],
    ) -> None:
        if size < 1:
            raise ValueError(f"ActorPool '{name}' size must be >= 1, got {size}.")
        self.name = name
        self.size = int(size)
        self._lock = threading.Lock()
        self._cursor = 0
        self._stopped = False
        self._refs: List[pykka.ActorRef[Any]] = [actor_factory() for _ in range(self.size)]

    @property
    def refs(self) -> List[pykka.ActorRef[Any]]:
        return list(self._refs)

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def _next_ref(self) -> pykka.ActorRef[Any]:
        with self._lock:
            if self._stopped or not self._refs:
                raise RuntimeError(f"ActorPool '{self.name}' is stopped.")
            ref = self._refs[self._cursor % len(self._refs)]
            self._cursor = (self._cursor + 1) % len(self._refs)
            return ref

    def ask_sync(self, message: Any, *, timeout: Optional[float] = None) -> _T:
        """Send ``message`` synchronously via Pykka ``ask(block=True)``."""
        ref = self._next_ref()
        return ref.ask(message, block=True, timeout=timeout)

    async def ask_async(self, message: Any, *, timeout: Optional[float] = None) -> _T:
        """Dispatch ``message`` without blocking the caller's ``asyncio`` event loop."""
        ref = self._next_ref()
        loop = asyncio.get_running_loop()
        async_fut: asyncio.Future[_T] = loop.create_future()
        ref.tell(AsyncActorRequest(payload=message, loop=loop, future=async_fut))
        if timeout is not None:
            return await asyncio.wait_for(async_fut, timeout=timeout)
        return await async_fut

    def stop_all(self, *, block: bool = True, timeout: float = 5.0) -> None:
        """Gracefully stop all actors in the pool."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            refs = list(self._refs)
        for ref in refs:
            try:
                ref.stop(block=block, timeout=timeout)
            except Exception as exc:
                logger.debug("actor_pool_stop_notice", pool=self.name, error=str(exc))


class SearchActorRuntime:
    """Lifecycle-managed registry holding the Graph, Embedding, and LLM Expansion Pykka pools."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._settings: Optional[Settings] = None
        self._client: Optional[Neo4jClient] = None
        self._embedding_cache: Optional[EmbeddingCache] = None
        self._graph_pool: Optional[ActorPool[Result[List[Dict[str, Any]]]]] = None
        self._embedding_pool: Optional[ActorPool[Result[List[List[float]]]]] = None
        self._llm_pool: Optional[ActorPool[Result[List[str]]]] = None

    @property
    def is_started(self) -> bool:
        with self._lock:
            return any(
                p is not None and not p.is_stopped for p in (self._graph_pool, self._embedding_pool, self._llm_pool)
            )

    @property
    def embedding_cache(self) -> Optional[EmbeddingCache]:
        with self._lock:
            return self._embedding_cache

    def _ensure_embedding_cache(
        self,
        settings: Settings,
        override_cache: Optional[EmbeddingCache] = None,
    ) -> EmbeddingCache:
        if override_cache is not None:
            self._embedding_cache = override_cache
            return override_cache
        cache = self._embedding_cache
        if cache is None:
            from gosmart_dictionary_service.service.embedding_service import embedding_service

            if (
                embedding_service.cache.max_size == settings.EMBEDDING_CACHE_MAX_SIZE
                and embedding_service.cache.ttl_sec == settings.EMBEDDING_CACHE_TTL_SEC
            ):
                cache = embedding_service.cache
            else:
                cache = EmbeddingCache(
                    max_size=settings.EMBEDDING_CACHE_MAX_SIZE,
                    ttl_sec=settings.EMBEDDING_CACHE_TTL_SEC,
                )
            self._embedding_cache = cache
        return cache

    def start(
        self,
        *,
        settings: Optional[Settings] = None,
        client: Optional[Neo4jClient] = None,
        embedding_cache: Optional[EmbeddingCache] = None,
    ) -> None:
        """Eagerly start all configured search actor pools (idempotent)."""
        cfg = settings or get_settings()
        if not cfg.SEARCH_ACTORS_ENABLED:
            return
        with self._lock:
            self._settings = cfg
            if client is not None:
                self._client = client
            elif self._client is None:
                self._client = neo4j_client
            cache = self._ensure_embedding_cache(cfg, embedding_cache)
            self.get_graph_pool(settings=cfg, client=self._client)
            self.get_embedding_pool(settings=cfg, embedding_cache=cache)
            self.get_llm_pool(settings=cfg)
            logger.info(
                "search_actor_runtime_started",
                graph_pool_size=cfg.GRAPH_QUERY_ACTOR_POOL_SIZE,
                embedding_pool_size=cfg.EMBEDDING_ACTOR_POOL_SIZE,
                llm_pool_size=cfg.LLM_EXPANSION_ACTOR_POOL_SIZE,
            )

    def shutdown(self, *, block: bool = True, timeout: float = 5.0) -> None:
        """Stop all active search actor pools cleanly."""
        with self._lock:
            pools = [self._graph_pool, self._embedding_pool, self._llm_pool]
            self._graph_pool = None
            self._embedding_pool = None
            self._llm_pool = None
            self._settings = None
            self._client = None
        for pool in pools:
            if pool is not None:
                pool.stop_all(block=block, timeout=timeout)
        if any(p is not None for p in pools):
            logger.info("search_actor_runtime_stopped")

    def get_graph_pool(
        self,
        *,
        settings: Optional[Settings] = None,
        client: Optional[Neo4jClient] = None,
    ) -> ActorPool[Result[List[Dict[str, Any]]]]:
        with self._lock:
            existing = self._graph_pool
            if existing is not None and not existing.is_stopped:
                return existing
            from gosmart_dictionary_service.actor.graph_query_actor import GraphQueryActor

            cfg = settings or self._settings or get_settings()
            target_client = client or self._client or neo4j_client
            self._settings = cfg
            self._client = target_client
            pool: ActorPool[Result[List[Dict[str, Any]]]] = ActorPool(
                name="graph_query",
                size=cfg.GRAPH_QUERY_ACTOR_POOL_SIZE,
                actor_factory=lambda: GraphQueryActor.start(client=target_client),
            )
            self._graph_pool = pool
            return pool

    def get_embedding_pool(
        self,
        *,
        settings: Optional[Settings] = None,
        embedding_cache: Optional[EmbeddingCache] = None,
    ) -> ActorPool[Result[List[List[float]]]]:
        with self._lock:
            existing = self._embedding_pool
            if existing is not None and not existing.is_stopped:
                return existing
            from gosmart_dictionary_service.actor.embedding_actor import EmbeddingActor

            cfg = settings or self._settings or get_settings()
            self._settings = cfg
            cache = self._ensure_embedding_cache(cfg, embedding_cache)
            pool: ActorPool[Result[List[List[float]]]] = ActorPool(
                name="embedding",
                size=cfg.EMBEDDING_ACTOR_POOL_SIZE,
                actor_factory=lambda: EmbeddingActor.start(settings=cfg, cache=cache),
            )
            self._embedding_pool = pool
            return pool

    def get_llm_pool(
        self,
        *,
        settings: Optional[Settings] = None,
    ) -> ActorPool[Result[List[str]]]:
        with self._lock:
            existing = self._llm_pool
            if existing is not None and not existing.is_stopped:
                return existing
            from gosmart_dictionary_service.actor.llm_expansion_actor import LLMExpansionActor

            cfg = settings or self._settings or get_settings()
            self._settings = cfg
            pool: ActorPool[Result[List[str]]] = ActorPool(
                name="llm_expansion",
                size=cfg.LLM_EXPANSION_ACTOR_POOL_SIZE,
                actor_factory=lambda: LLMExpansionActor.start(settings=cfg),
            )
            self._llm_pool = pool
            return pool

    async def execute_read_async(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        *,
        database: Optional[str] = None,
        settings: Optional[Settings] = None,
        client: Optional[Neo4jClient] = None,
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        pool = self.get_graph_pool(settings=settings, client=client)
        res = await pool.ask_async(
            GraphQueryMessage(query=query, parameters=dict(parameters or {}), database=database),
            timeout=timeout,
        )
        if res.status != STATUS_OK or res.value is None:
            raise RuntimeError(res.message)
        return res.value

    async def compute_vectors_async(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT",
        titles: Optional[Sequence[Optional[str]]] = None,
        use_cache: bool = True,
        embedding_cache: Optional[EmbeddingCache] = None,
        settings: Optional[Settings] = None,
        timeout: Optional[float] = None,
    ) -> List[List[float]]:
        if not texts:
            return []
        pool = self.get_embedding_pool(settings=settings, embedding_cache=embedding_cache)
        res = await pool.ask_async(
            EmbedTextsMessage(
                texts=list(texts),
                config=config,
                task_type=task_type,
                titles=list(titles) if titles is not None else None,
                use_cache=use_cache,
            ),
            timeout=timeout,
        )
        if res.status != STATUS_OK or res.value is None:
            raise RuntimeError(res.message)
        return res.value

    async def expand_phrases_async(
        self,
        *,
        seed_query: str,
        raw_query: str,
        normalized_query: str,
        context_notes: Sequence[str],
        max_phrases: int,
        config: LLM_Config,
        settings: Optional[Settings] = None,
        timeout: Optional[float] = None,
    ) -> List[str]:
        if max_phrases <= 0 or not seed_query.strip():
            return []
        pool = self.get_llm_pool(settings=settings)
        res = await pool.ask_async(
            ExpandQueryPhrasesMessage(
                seed_query=seed_query,
                raw_query=raw_query,
                normalized_query=normalized_query,
                context_notes=list(context_notes),
                max_phrases=max_phrases,
                config=config,
            ),
            timeout=timeout,
        )
        if res.status != STATUS_OK or res.value is None:
            raise RuntimeError(res.message)
        return res.value


search_actor_runtime = SearchActorRuntime()

__all__ = [
    "ActorPool",
    "AsyncActorRequest",
    "SearchActorRuntime",
    "dispatch_actor_message",
    "search_actor_runtime",
]
