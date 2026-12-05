"""Unit tests for Pykka search actor pools, persistent per-actor loops, and EmbeddingCache."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

import pykka
import pytest

from gosmart_dictionary_service.actor.embedding_actor import EmbeddingActor
from gosmart_dictionary_service.actor.graph_query_actor import GraphQueryActor
from gosmart_dictionary_service.actor.llm_expansion_actor import LLMExpansionActor
from gosmart_dictionary_service.actor.pool import (
    ActorPool,
    SearchActorRuntime,
    dispatch_actor_message,
)
from gosmart_dictionary_service.core.config import Settings
from gosmart_dictionary_service.model import embedding as embedding_model
from gosmart_dictionary_service.model.actor_message import (
    EmbedTextsMessage,
    ExpandQueryPhrasesMessage,
    GraphQueryMessage,
)
from gosmart_dictionary_service.model.embedding import EmbeddingCache
from gosmart_dictionary_service.model.llm_config import LLM_Config
from gosmart_dictionary_service.model.result import STATUS_BAD_REQUEST, STATUS_INTERNAL_ERROR, STATUS_OK
from gosmart_dictionary_service.service.embedding_service import _build_cache_key


class _EchoActor(pykka.ThreadingActor):
    def __init__(self, worker_id: int) -> None:
        super().__init__()
        self._worker_id = worker_id

    def on_receive(self, message: Any) -> Any:
        return dispatch_actor_message(self._handle, message)

    def _handle(self, payload: Any) -> Dict[str, Any]:
        if isinstance(payload, dict) and payload.get("sleep"):
            time.sleep(float(payload["sleep"]))
        if payload == "boom":
            raise ValueError("intentional actor failure")
        return {"worker_id": self._worker_id, "thread": threading.get_ident(), "payload": payload}


def _make_embed_cfg(model: str = "gemini-embedding-2", dimensions: int = 3) -> LLM_Config:
    return LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model=model,
        url="http://localhost:11434",
        dimensions=dimensions,
    )


def _make_inference_cfg(model: str = "gemini-3.1-flash-lite") -> LLM_Config:
    return LLM_Config(
        tag="inference-v1",
        provider="ollama",
        model=model,
        url="http://localhost:11434",
    )


def test_actor_pool_round_robin_ask_async_and_stop_all() -> None:
    counter = 0

    def _spawn() -> pykka.ActorRef[Any]:
        nonlocal counter
        counter += 1
        return _EchoActor.start(worker_id=counter)

    pool: ActorPool[Dict[str, Any]] = ActorPool(name="echo", size=3, actor_factory=_spawn)
    try:
        assert pool.size == 3
        assert not pool.is_stopped

        async def _run() -> List[Dict[str, Any]]:
            # Dispatch 3 concurrent sleeps of 0.08s; round-robin across 3 threads finishes in ~0.08s
            # Also verify a concurrent event-loop heartbeat coroutine ticks unimpeded (non-blocking ask_async).
            ticks: List[int] = []

            async def _heartbeat() -> None:
                for i in range(3):
                    await asyncio.sleep(0.015)
                    ticks.append(i)

            t0 = time.perf_counter()
            res = await asyncio.gather(
                pool.ask_async({"sleep": 0.08, "idx": 1}),
                pool.ask_async({"sleep": 0.08, "idx": 2}),
                pool.ask_async({"sleep": 0.08, "idx": 3}),
                _heartbeat(),
            )
            elapsed = time.perf_counter() - t0
            assert len(ticks) == 3
            assert elapsed < 0.20
            return res[:3]  # type: ignore[return-value]

        replies = asyncio.run(_run())
        assert [r["worker_id"] for r in replies] == [1, 2, 3]
        assert len({r["thread"] for r in replies}) == 3

        sync_reply = pool.ask_sync({"ping": "pong"})
        assert sync_reply["payload"] == {"ping": "pong"}

        with pytest.raises(ValueError, match="intentional actor failure"):
            asyncio.run(pool.ask_async("boom"))
    finally:
        pool.stop_all(block=True)

    assert pool.is_stopped
    with pytest.raises(RuntimeError, match="stopped"):
        pool.ask_sync({"ping": "after_stop"})


def test_graph_query_actor_executes_sync_driver_reads() -> None:
    recorded: List[Dict[str, Any]] = []

    class _FakeRecord:
        def __init__(self, row: Dict[str, Any]) -> None:
            self._row = row

        def data(self) -> Dict[str, Any]:
            return dict(self._row)

    class _FakeTx:
        def run(self, query: str, parameters: Optional[Dict[str, Any]] = None) -> List[_FakeRecord]:
            recorded.append({"query": query, "params": dict(parameters or {})})
            return [_FakeRecord({"code": "87279-6", "display": "CT Chest"})]

    class _FakeSession:
        def __init__(self, database: Optional[str]) -> None:
            self.database = database

        def __enter__(self) -> _FakeSession:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def execute_read(self, fn: Any) -> Any:
            return fn(_FakeTx())

    class _FakeDriver:
        def session(self, database: Optional[str] = None) -> _FakeSession:
            return _FakeSession(database)

    class _FakeNeo4j:
        def __init__(self) -> None:
            self.settings = Settings(DB_DATABASE="neo4j")

        def get_sync_driver(self) -> _FakeDriver:
            return _FakeDriver()

    ref = GraphQueryActor.start(client=_FakeNeo4j())  # type: ignore[arg-type]
    try:
        res = ref.ask(
            GraphQueryMessage(query="MATCH (c:Concept) RETURN c LIMIT 1", parameters={"k": "v"}),
            block=True,
        )
        assert res.status == STATUS_OK
        assert res.value == [{"code": "87279-6", "display": "CT Chest"}]
        assert recorded == [{"query": "MATCH (c:Concept) RETURN c LIMIT 1", "params": {"k": "v"}}]

        bad_res = ref.ask(12345, block=True)
        assert bad_res.status == STATUS_BAD_REQUEST
    finally:
        ref.stop(block=True)


def test_embedding_cache_lru_ttl_and_model_switch_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(embedding_model.time, "monotonic", lambda: now[0])
    cache = EmbeddingCache(max_size=2, ttl_sec=5.0)
    cfg_a = _make_embed_cfg(model="model-a", dimensions=3)
    cfg_b = _make_embed_cfg(model="model-b", dimensions=3)

    key_a1 = _build_cache_key(cfg_a, task_type="RETRIEVAL_QUERY", title=None, text="pneumonia")
    key_a2 = _build_cache_key(cfg_a, task_type="RETRIEVAL_DOCUMENT", title=None, text="pneumonia")
    key_b1 = _build_cache_key(cfg_b, task_type="RETRIEVAL_QUERY", title=None, text="pneumonia")
    key_c = _build_cache_key(cfg_a, task_type="RETRIEVAL_QUERY", title=None, text="atelectasis")
    key_d = _build_cache_key(cfg_a, task_type="RETRIEVAL_QUERY", title=None, text="effusion")

    # Task type & model isolation
    assert key_a1 != key_a2
    assert key_a1 != key_b1

    cache.set(key_a1, [1.0, 0.0, 0.0])
    cache.set(key_a2, [0.0, 1.0, 0.0])
    assert cache.get(key_b1) is None
    assert cache.get(key_a1) == [1.0, 0.0, 0.0]  # promotes key_a1 to MRU; key_a2 is LRU

    # Inserting key_c evicts LRU (key_a2)
    cache.set(key_c, [0.0, 0.0, 1.0])
    assert cache.get(key_a2) is None
    assert cache.get(key_a1) == [1.0, 0.0, 0.0]

    # TTL expiration
    now[0] = 105.0
    assert cache.get(key_a1) is None

    # Adding new entry after expiry works cleanly
    cache.set(key_d, [0.5, 0.5, 0.0])
    assert cache.get(key_d) == [0.5, 0.5, 0.0]


def test_embedding_actor_reuses_persistent_loop_and_shared_cache() -> None:
    seen_loop_ids: List[int] = []
    seen_texts: List[List[str]] = []

    async def _fake_embed_texts(
        self: Any,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: str,
        titles: Optional[Sequence[Optional[str]]],
    ) -> Sequence[Sequence[float]]:
        del self, config, task_type, titles
        seen_loop_ids.append(id(asyncio.get_running_loop()))
        seen_texts.append(list(texts))
        return [[1.0, 0.0, 0.0] for _ in texts]

    cache = EmbeddingCache(max_size=16, ttl_sec=60.0)
    cfg = _make_embed_cfg()

    with patch(
        "gosmart_dictionary_service.service.embedding_service.EmbeddingService._embed_with_genkit",
        new=_fake_embed_texts,
    ):
        ref = EmbeddingActor.start(settings=Settings(), cache=cache)
        try:
            res1 = ref.ask(
                EmbedTextsMessage(texts=["chest ct", "lung nodule"], config=cfg, task_type="RETRIEVAL_QUERY"),
                block=True,
            )
            assert res1.status == STATUS_OK
            assert len(res1.value or []) == 2

            # Second message: "chest ct" hits shared cache; ONLY "pleural effusion" hits provider,
            # AND runs on the SAME persistent per-actor asyncio event loop!
            res2 = ref.ask(
                EmbedTextsMessage(texts=["chest ct", "pleural effusion"], config=cfg, task_type="RETRIEVAL_QUERY"),
                block=True,
            )
            assert res2.status == STATUS_OK
            assert len(res2.value or []) == 2
        finally:
            ref.stop(block=True)

    assert len(seen_loop_ids) == 2
    assert seen_loop_ids[0] == seen_loop_ids[1]
    assert seen_texts == [["chest ct", "lung nodule"], ["pleural effusion"]]


def test_llm_expansion_actor_reuses_loop_and_parses_phrases() -> None:
    seen_loop_ids: List[int] = []

    class _FakeGenkit:
        async def generate(self, **_kwargs: Any) -> Any:
            seen_loop_ids.append(id(asyncio.get_running_loop()))
            return SimpleNamespace(text="1. thoracic computed tomography\n2. chest CT scan\n")

    cfg = _make_inference_cfg()

    with patch.object(LLMExpansionActor, "_get_or_create_genkit_client", return_value=(_FakeGenkit(), "ollama/model")):
        ref = LLMExpansionActor.start(settings=Settings())
        try:
            res1 = ref.ask(
                ExpandQueryPhrasesMessage(
                    seed_query="CT chest",
                    raw_query="CT chest",
                    normalized_query="CT chest",
                    max_phrases=2,
                    config=cfg,
                ),
                block=True,
            )
            res2 = ref.ask(
                ExpandQueryPhrasesMessage(
                    seed_query="CT abdomen",
                    raw_query="CT abdomen",
                    normalized_query="CT abdomen",
                    max_phrases=2,
                    config=cfg,
                ),
                block=True,
            )
            assert res1.status == STATUS_OK
            assert res1.value == ["thoracic computed tomography", "chest CT scan"]
            assert res2.status == STATUS_OK
            assert len(seen_loop_ids) == 2
            assert seen_loop_ids[0] == seen_loop_ids[1]

            bad = ref.ask("wrong-type", block=True)
            assert bad.status == STATUS_BAD_REQUEST
        finally:
            ref.stop(block=True)


def test_search_actor_runtime_lifecycle_and_error_handling() -> None:
    runtime = SearchActorRuntime()
    cfg = Settings(
        SEARCH_ACTORS_ENABLED=True,
        GRAPH_QUERY_ACTOR_POOL_SIZE=2,
        EMBEDDING_ACTOR_POOL_SIZE=2,
        LLM_EXPANSION_ACTOR_POOL_SIZE=2,
    )

    class _BoomNeo4j:
        def __init__(self) -> None:
            self.settings = cfg

        def get_sync_driver(self) -> Any:
            raise RuntimeError("driver offline")

    try:
        runtime.start(settings=cfg, client=_BoomNeo4j())  # type: ignore[arg-type]
        assert runtime.is_started

        async def _call_fail() -> None:
            await runtime.execute_read_async("RETURN 1")

        with pytest.raises(RuntimeError, match="driver offline"):
            asyncio.run(_call_fail())
    finally:
        runtime.shutdown(block=True)

    assert not runtime.is_started
    assert STATUS_INTERNAL_ERROR != STATUS_OK
