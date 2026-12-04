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
from gosmart_dictionary_service.model.embedding import normalize_and_truncate_vector
from gosmart_dictionary_service.model.llm_config import DEFAULT_EMBEDDING_CONFIG_TAG, LLM_Config
from gosmart_dictionary_service.service.llm_config_service import DEFAULT_LLM_GROUP_NAME, LLMConfigService
from gosmart_dictionary_service.service.system_service import normalize_test_id, resolve_root_group_code

logger = get_logger("gosmart_ds.embedding")

EmbedVectorsFn = Callable[[Sequence[str], LLM_Config], Sequence[Sequence[float]]]


class EmbeddingService:
    """Computes L2-normalized runtime vectors using dynamic Neo4j ``LLM_Config`` records."""

    def __init__(
        self,
        *,
        client: Optional[Neo4jClient] = None,
        llm_config_service: Optional[LLMConfigService] = None,
        settings: Optional[Settings] = None,
        embed_fn: Optional[EmbedVectorsFn] = None,
    ) -> None:
        self.client = client or neo4j_client
        self.llm_config_service = llm_config_service or LLMConfigService(client=self.client)
        self.settings = settings or get_settings()
        self._embed_fn = embed_fn
        self._client_lock = threading.Lock()
        self._genkit_clients: Dict[Tuple[Any, ...], Genkit] = {}

    def _get_or_create_genkit_client(self, config: LLM_Config) -> Tuple[Genkit, Any]:
        """Build or reuse a Genkit client + embedder reference for the given ``LLM_Config``."""
        provider = config.provider.strip().lower()
        resolved_key = config.resolve_api_key()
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

    async def compute_vectors(
        self,
        texts: Sequence[str],
        config: LLM_Config,
    ) -> List[List[float]]:
        """Compute L2-normalized vectors for a batch of texts asynchronously."""
        if not texts:
            return []

        if self._embed_fn is not None:
            raw_vectors = list(self._embed_fn(texts, config))
        else:
            ai, embedder_ref = self._get_or_create_genkit_client(config)
            embeddings = await ai.embed_many(embedder=embedder_ref, content=list(texts))
            raw_vectors = [emb.embedding for emb in embeddings]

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

    def compute_vectors_sync(
        self,
        texts: Sequence[str],
        config: LLM_Config,
    ) -> List[List[float]]:
        """Compute L2-normalized vectors synchronously (safe for worker threads)."""
        if not texts:
            return []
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
        return asyncio.run(self.compute_vectors(texts, config))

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
    "normalize_and_truncate_vector",
    "EmbeddingService",
    "embedding_service",
]
