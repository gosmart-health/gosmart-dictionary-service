"""Provider-agnostic runtime vector embedding computation service (Genkit)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Sequence
from typing import Any, Dict, List, Optional, Tuple

from genkit import Genkit
from genkit_google_genai import EmbeddingConfig, GoogleAI, VertexAI
from genkit_ollama import Ollama

from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.embedding import (
    EmbeddingCache,
    EmbeddingCacheKey,
    EmbeddingTaskType,
    normalize_and_truncate_vector,
)
from gosmart_dictionary_service.model.llm_config import (
    DEFAULT_EMBEDDING_CONFIG_TAG,
    LLM_Config,
    resolve_provider_api_key,
)
from gosmart_dictionary_service.service.llm_config_service import DEFAULT_LLM_GROUP_NAME, LLMConfigService
from gosmart_dictionary_service.service.system_service import normalize_test_id, resolve_root_group_code

logger = get_logger("gosmart_ds.embedding")

EmbedVectorsFn = Callable[[Sequence[str], LLM_Config], Sequence[Sequence[float]]]
_CLOUD_EMBED_PROVIDERS = frozenset({"googleai", "gemini", "vertexai"})


def _build_cache_key(
    config: LLM_Config,
    *,
    task_type: EmbeddingTaskType,
    title: Optional[str],
    text: str,
) -> EmbeddingCacheKey:
    norm_title = title.strip() if isinstance(title, str) and title.strip() else ""
    return (
        config.provider.strip().lower(),
        config.model.strip(),
        config.url,
        config.dimensions,
        config.dimensions_truncated,
        config.location,
        config.project_id or "",
        task_type,
        norm_title,
        text,
    )


def _format_ollama_texts(
    texts: Sequence[str],
    *,
    task_type: EmbeddingTaskType,
    titles: Optional[Sequence[Optional[str]]],
) -> List[str]:
    """Apply Ollama embedding prompt prefixes matching query vs. document retrieval semantics."""
    if task_type == "RETRIEVAL_QUERY":
        return [f"task: search result | query: {t}" for t in texts]
    if task_type == "RETRIEVAL_DOCUMENT":
        formatted: List[str] = []
        for idx, text in enumerate(texts):
            raw_title = titles[idx] if titles is not None else None
            doc_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "none"
            formatted.append(f"title: {doc_title} | text: {text}")
        return formatted
    return list(texts)


class EmbeddingService:
    """Computes L2-normalized runtime vectors using dynamic Neo4j ``LLM_Config`` records."""

    def __init__(
        self,
        *,
        client: Optional[Neo4jClient] = None,
        llm_config_service: Optional[LLMConfigService] = None,
        settings: Optional[Settings] = None,
        embed_fn: Optional[EmbedVectorsFn] = None,
        cache: Optional[EmbeddingCache] = None,
    ) -> None:
        self.client = client or neo4j_client
        self.llm_config_service = llm_config_service or LLMConfigService(client=self.client)
        self.settings = settings or get_settings()
        self._embed_fn = embed_fn
        self.cache = (
            cache
            if cache is not None
            else EmbeddingCache(
                max_size=self.settings.EMBEDDING_CACHE_MAX_SIZE,
                ttl_sec=self.settings.EMBEDDING_CACHE_TTL_SEC,
            )
        )
        self._client_lock = threading.Lock()
        self._genkit_clients: Dict[Tuple[Any, ...], Genkit] = {}

    def _get_or_create_genkit_client(self, config: LLM_Config) -> Tuple[Genkit, Any]:
        """Build or reuse a Genkit client + embedder reference for the given ``LLM_Config``."""
        provider = config.provider.strip().lower()
        resolved_key = resolve_provider_api_key(config, self.settings)
        project_id = config.project_id or self.settings.VERTEX_AI_PROJECT_ID
        location = config.location or self.settings.VERTEX_AI_LOCATION
        fingerprint = config.client_fingerprint(resolved_api_key=resolved_key, fallback_project_id=project_id)

        with self._client_lock:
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
                    raise ValueError(
                        f"Unsupported embedding provider '{provider}'. Supported providers: ollama, googleai, vertexai."
                    )
                ai = Genkit(plugins=[plugin])
                self._genkit_clients[fingerprint] = ai

        output_dim = config.dimensions_truncated or config.dimensions
        if provider == "ollama":
            embedder_ref: Any = config.model if config.model.startswith("ollama/") else f"ollama/{config.model}"
        elif provider in {"googleai", "gemini"}:
            clean_model = config.model.removeprefix("googleai/")
            embedder_ref = GoogleAI.embedder(
                clean_model,
                config=EmbeddingConfig(task_type="RETRIEVAL_DOCUMENT", output_dimensionality=output_dim),
            )
        elif provider == "vertexai":
            clean_model = config.model.removeprefix("vertexai/")
            embedder_ref = VertexAI.embedder(
                clean_model,
                config=EmbeddingConfig(task_type="RETRIEVAL_DOCUMENT", output_dimensionality=output_dim),
            )
        else:
            raise ValueError(f"Unsupported embedding provider '{provider}'.")

        return ai, embedder_ref

    async def _embed_with_genkit(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: EmbeddingTaskType,
        titles: Optional[Sequence[Optional[str]]],
    ) -> Sequence[Sequence[float]]:
        ai, embedder_ref = self._get_or_create_genkit_client(config)
        provider = config.provider.strip().lower()

        if provider == "ollama":
            formatted_texts = _format_ollama_texts(texts, task_type=task_type, titles=titles)
            embeddings = await ai.embed_many(embedder=embedder_ref, content=formatted_texts)
            return [emb.embedding for emb in embeddings]

        if provider in _CLOUD_EMBED_PROVIDERS:
            output_dim = config.dimensions_truncated or config.dimensions
            grouped_indices: Dict[Optional[str], List[int]] = {}
            for idx in range(len(texts)):
                raw_title = titles[idx] if (titles is not None and task_type == "RETRIEVAL_DOCUMENT") else None
                title_val = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
                grouped_indices.setdefault(title_val, []).append(idx)

            if len(grouped_indices) == 1:
                only_title = next(iter(grouped_indices.keys()))
                embed_cfg = EmbeddingConfig(
                    task_type=task_type,
                    output_dimensionality=output_dim,
                    title=only_title,
                )
                embeddings = await ai.embed_many(
                    embedder=embedder_ref,
                    content=list(texts),
                    config=embed_cfg,
                )
                return [emb.embedding for emb in embeddings]

            # Batch by distinct document title while preserving input order
            async def _run_group(
                group_title: Optional[str],
                idxs: List[int],
            ) -> Tuple[List[int], List[Sequence[float]]]:
                group_texts = [texts[i] for i in idxs]
                group_cfg = EmbeddingConfig(
                    task_type=task_type,
                    output_dimensionality=output_dim,
                    title=group_title,
                )
                group_embs = await ai.embed_many(
                    embedder=embedder_ref,
                    content=group_texts,
                    config=group_cfg,
                )
                return idxs, [emb.embedding for emb in group_embs]

            results = await asyncio.gather(*(_run_group(t, idxs) for t, idxs in grouped_indices.items()))
            ordered: List[Optional[Sequence[float]]] = [None] * len(texts)
            for idxs, vecs in results:
                if len(vecs) != len(idxs):
                    raise RuntimeError(
                        f"Embedding provider '{config.provider}/{config.model}' returned {len(vecs)} vectors "
                        f"for {len(idxs)} input texts."
                    )
                for pos, vec in zip(idxs, vecs):
                    ordered[pos] = vec
            return [v for v in ordered if v is not None]

        raise ValueError(f"Unsupported embedding provider '{provider}'.")

    async def compute_vectors(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT",
        titles: Optional[Sequence[Optional[str]]] = None,
        use_cache: bool = True,
    ) -> List[List[float]]:
        """Compute L2-normalized vectors for a batch of texts asynchronously."""
        if not texts:
            return []

        if titles is not None and len(titles) != len(texts):
            raise ValueError(f"titles length ({len(titles)}) must match texts length ({len(texts)}).")

        expected_dim = config.dimensions_truncated or config.dimensions

        if self._embed_fn is not None:
            raw_vectors = list(self._embed_fn(texts, config))
            if len(raw_vectors) != len(texts):
                raise RuntimeError(
                    f"Embedding provider '{config.provider}/{config.model}' returned {len(raw_vectors)} vectors "
                    f"for {len(texts)} input texts."
                )
            return [
                normalize_and_truncate_vector(
                    vec,
                    dimensions_truncated=config.dimensions_truncated,
                    expected_dimensions=expected_dim,
                )
                for vec in raw_vectors
            ]

        cache_active = use_cache and self.cache is not None and self.cache.enabled
        if not cache_active:
            raw_vectors = await self._embed_with_genkit(
                texts,
                config,
                task_type=task_type,
                titles=titles,
            )
            if len(raw_vectors) != len(texts):
                raise RuntimeError(
                    f"Embedding provider '{config.provider}/{config.model}' returned {len(raw_vectors)} vectors "
                    f"for {len(texts)} input texts."
                )
            return [
                normalize_and_truncate_vector(
                    vec,
                    dimensions_truncated=config.dimensions_truncated,
                    expected_dimensions=expected_dim,
                )
                for vec in raw_vectors
            ]

        assert self.cache is not None
        keys: List[EmbeddingCacheKey] = [
            _build_cache_key(
                config,
                task_type=task_type,
                title=titles[idx] if (titles is not None and task_type == "RETRIEVAL_DOCUMENT") else None,
                text=text,
            )
            for idx, text in enumerate(texts)
        ]
        cached_by_idx = self.cache.get_many(keys)
        if len(cached_by_idx) == len(texts):
            return [cached_by_idx[i] for i in range(len(texts))]

        ordered_out: List[Optional[List[float]]] = [cached_by_idx.get(i) for i in range(len(texts))]
        unique_miss_keys: Dict[EmbeddingCacheKey, Tuple[str, Optional[str], List[int]]] = {}
        for idx, key in enumerate(keys):
            if idx in cached_by_idx:
                continue
            raw_title = titles[idx] if (titles is not None and task_type == "RETRIEVAL_DOCUMENT") else None
            if key not in unique_miss_keys:
                unique_miss_keys[key] = (texts[idx], raw_title, [idx])
            else:
                unique_miss_keys[key][2].append(idx)

        miss_keys = list(unique_miss_keys.keys())
        miss_texts = [unique_miss_keys[k][0] for k in miss_keys]
        miss_titles: Optional[List[Optional[str]]] = (
            [unique_miss_keys[k][1] for k in miss_keys] if titles is not None else None
        )

        raw_vectors = await self._embed_with_genkit(
            miss_texts,
            config,
            task_type=task_type,
            titles=miss_titles,
        )
        if len(raw_vectors) != len(miss_texts):
            raise RuntimeError(
                f"Embedding provider '{config.provider}/{config.model}' returned {len(raw_vectors)} vectors "
                f"for {len(miss_texts)} input texts."
            )

        to_cache: List[Tuple[EmbeddingCacheKey, Sequence[float]]] = []
        for key, raw_vec in zip(miss_keys, raw_vectors):
            norm_vec = normalize_and_truncate_vector(
                raw_vec,
                dimensions_truncated=config.dimensions_truncated,
                expected_dimensions=expected_dim,
            )
            to_cache.append((key, norm_vec))
            for pos in unique_miss_keys[key][2]:
                ordered_out[pos] = list(norm_vec)

        self.cache.set_many(to_cache)
        return [vec for vec in ordered_out if vec is not None]

    def compute_vectors_sync(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT",
        titles: Optional[Sequence[Optional[str]]] = None,
        use_cache: bool = True,
    ) -> List[List[float]]:
        """Compute L2-normalized vectors synchronously (safe for worker threads)."""
        if not texts:
            return []
        if titles is not None and len(titles) != len(texts):
            raise ValueError(f"titles length ({len(titles)}) must match texts length ({len(texts)}).")
        if self._embed_fn is not None:
            raw_vectors = list(self._embed_fn(texts, config))
            if len(raw_vectors) != len(texts):
                raise RuntimeError(
                    f"Embedding provider '{config.provider}/{config.model}' returned {len(raw_vectors)} vectors "
                    f"for {len(texts)} input texts."
                )
            expected_dim = config.dimensions_truncated or config.dimensions
            return [
                normalize_and_truncate_vector(
                    vec,
                    dimensions_truncated=config.dimensions_truncated,
                    expected_dimensions=expected_dim,
                )
                for vec in raw_vectors
            ]
        return asyncio.run(
            self.compute_vectors(
                texts,
                config,
                task_type=task_type,
                titles=titles,
                use_cache=use_cache,
            )
        )

    async def embed_document(
        self,
        text: str,
        config: LLM_Config,
        *,
        title: Optional[str] = None,
        use_cache: bool = True,
    ) -> List[float]:
        """Compute a single L2-normalized document embedding with ``RETRIEVAL_DOCUMENT`` semantics."""
        vectors = await self.compute_vectors(
            [text],
            config,
            task_type="RETRIEVAL_DOCUMENT",
            titles=[title] if title is not None else None,
            use_cache=use_cache,
        )
        return vectors[0]

    async def embed_query(
        self,
        query: str,
        config: LLM_Config,
        *,
        use_cache: bool = True,
    ) -> List[float]:
        """Compute a single L2-normalized query embedding with ``RETRIEVAL_QUERY`` semantics."""
        vectors = await self.compute_vectors(
            [query],
            config,
            task_type="RETRIEVAL_QUERY",
            use_cache=use_cache,
        )
        return vectors[0]

    def resolve_embedding_config_sync(
        self,
        *,
        tag: str = DEFAULT_EMBEDDING_CONFIG_TAG,
        group_id: Optional[str] = None,
        group_code: Optional[str] = None,
        group_name: Optional[str] = DEFAULT_LLM_GROUP_NAME,
        test_id: Optional[str] = None,
        config_override: Optional[LLM_Config] = None,
    ) -> LLM_Config:
        """Resolve the active embedding ``LLM_Config`` synchronously from Neo4j."""
        if config_override is not None:
            return config_override

        norm_test_id = normalize_test_id(test_id)
        effective_group_code = group_code
        if not group_id and not effective_group_code and norm_test_id:
            effective_group_code = resolve_root_group_code(norm_test_id)

        cfg = self.llm_config_service.get_llm_config_by_tag_sync(
            tag,
            group_id=group_id,
            group_code=effective_group_code,
            group_name=group_name,
            test_id=norm_test_id,
        )
        if cfg is None:
            raise LookupError(
                f"Active LLM_Config with tag='{tag}' not found "
                f"(group_id={group_id!r}, group_code={effective_group_code!r}, "
                f"group_name={group_name!r}, test_id={norm_test_id!r}). "
                "Run system bootstrap first."
            )
        return cfg


embedding_service = EmbeddingService()

__all__ = [
    "EmbedVectorsFn",
    "EmbeddingCache",
    "normalize_and_truncate_vector",
    "EmbeddingService",
    "embedding_service",
]
