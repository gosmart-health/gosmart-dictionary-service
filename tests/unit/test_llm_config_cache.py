"""Unit tests for LLMConfigService TTL cache hits, expiry, and write invalidation."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from gosmart_dictionary_service.core.config import Settings
from gosmart_dictionary_service.model.llm_config import LLM_Config
from gosmart_dictionary_service.service.llm_config_service import LLMConfigService


class _FakeNeo4jForConfigCache:
    def __init__(self, initial_model: str = "gemini-embedding-2") -> None:
        self.model = initial_model
        self.async_queries = 0
        self.sync_queries = 0
        self.return_none = False

    def _row(self) -> Dict[str, Any]:
        return {
            "config": {
                "id": "cfg-1",
                "tag": "embedding-v1",
                "provider": "googleai",
                "model": self.model,
                "url": "",
                "dimensions": 768,
                "is_active": True,
            },
            "groups": [{"id": "grp-1", "code": "DEFAULT", "name": "GoSmart Health"}],
        }

    async def execute_query(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        database: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        del parameters, database
        if "SET l.Action = 'DELETE'" in query:
            return [{"id": "cfg-1"}]
        if "MERGE (l:LLM_Config" in query:
            return [self._row()]
        self.async_queries += 1
        if self.return_none:
            return []
        return [self._row()]

    def execute_write_tx_sync(self, fn: Any) -> Any:
        row = self._row()

        class _SyncRes:
            def single(self) -> Any:
                class _Rec:
                    def data(self) -> Dict[str, Any]:
                        return row

                return _Rec()

        class _Tx:
            def run(self, *_args: Any, **_kwargs: Any) -> _SyncRes:
                return _SyncRes()

        return fn(_Tx())

    def get_sync_driver(self) -> Any:
        outer = self

        class _SingleRec:
            def data(self) -> Dict[str, Any]:
                return outer._row()

            def __getitem__(self, key: str) -> Any:
                return outer._row()[key]

        class _SyncResult:
            def single(self) -> Optional[_SingleRec]:
                if outer.return_none:
                    return None
                return _SingleRec()

        class _SyncSession:
            def __enter__(self) -> _SyncSession:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def run(self, *_args: Any, **_kwargs: Any) -> _SyncResult:
                outer.sync_queries += 1
                return _SyncResult()

        class _Driver:
            def session(self, database: Optional[str] = None) -> _SyncSession:
                del database
                return _SyncSession()

        return _Driver()

    @property
    def settings(self) -> Settings:
        return Settings(DB_DATABASE="neo4j")


def test_llm_config_service_caches_positive_hits_and_deep_copies() -> None:
    client = _FakeNeo4jForConfigCache(initial_model="model-v1")
    svc = LLMConfigService(client=client, settings=Settings(LLM_CONFIG_CACHE_TTL_SEC=60.0))  # type: ignore[arg-type]

    cfg1 = asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT"))
    assert cfg1 is not None
    assert cfg1.model == "model-v1"
    # Mutating returned copy must not corrupt cached object
    cfg1.model = "mutated-local"

    cfg2 = asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT"))
    assert cfg2 is not None
    assert cfg2.model == "model-v1"
    assert client.async_queries == 1

    # Sync lookup hits the same cache without querying Neo4j sync driver
    cfg3 = svc.get_llm_config_by_tag_sync("embedding-v1", group_code="DEFAULT")
    assert cfg3 is not None
    assert cfg3.model == "model-v1"
    assert client.sync_queries == 0


def test_llm_config_service_does_not_cache_missing_configs_and_respects_ttl() -> None:
    client = _FakeNeo4jForConfigCache()
    client.return_none = True
    svc = LLMConfigService(client=client, settings=Settings(LLM_CONFIG_CACHE_TTL_SEC=0.05))  # type: ignore[arg-type]

    assert asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT")) is None
    assert asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT")) is None
    assert client.async_queries == 2  # Missing configs are not cached

    client.return_none = False
    assert svc.get_llm_config_by_tag_sync("embedding-v1", group_code="DEFAULT") is not None
    assert client.sync_queries == 1
    assert svc.get_llm_config_by_tag_sync("embedding-v1", group_code="DEFAULT") is not None
    assert client.sync_queries == 1  # Hit

    import time

    time.sleep(0.07)
    assert svc.get_llm_config_by_tag_sync("embedding-v1", group_code="DEFAULT") is not None
    assert client.sync_queries == 2  # Refetched after TTL expiration


def test_llm_config_service_invalidates_cache_on_upsert_and_delete() -> None:
    client = _FakeNeo4jForConfigCache(initial_model="model-v1")
    svc = LLMConfigService(client=client, settings=Settings(LLM_CONFIG_CACHE_TTL_SEC=60.0))  # type: ignore[arg-type]

    assert asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT")) is not None
    assert client.async_queries == 1

    client.model = "model-v2"
    asyncio.run(
        svc.upsert_llm_config(
            LLM_Config(tag="embedding-v1", provider="googleai", model="model-v2", dimensions=768),
            group_id="grp-1",
        )
    )
    updated = asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT"))
    assert updated is not None
    assert updated.model == "model-v2"
    assert client.async_queries == 2

    client.model = "model-v3"
    svc.upsert_llm_config_sync(
        LLM_Config(tag="embedding-v1", provider="googleai", model="model-v3", dimensions=768),
        group_id="grp-1",
    )
    updated_sync = svc.get_llm_config_by_tag_sync("embedding-v1", group_code="DEFAULT")
    assert updated_sync is not None
    assert updated_sync.model == "model-v3"
    assert client.sync_queries == 1

    # Delete invalidates cache as well
    asyncio.run(svc.delete_llm_config("cfg-1"))
    asyncio.run(svc.get_llm_config_by_tag("embedding-v1", group_code="DEFAULT"))
    assert client.async_queries == 3
