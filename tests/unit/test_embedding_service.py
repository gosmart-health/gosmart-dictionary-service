"""Unit tests for runtime EmbeddingService vector computation and LLM_Config resolution."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr

from gosmart_dictionary_service.model.llm_config import LLM_Config
from gosmart_dictionary_service.service.embedding_service import (
    EmbeddingService,
    normalize_and_truncate_vector,
)
from tests.conftest import make_test_settings


def _deterministic_embed_fn(dims: int = 8):
    calls: list[list[str]] = []

    def _embed(texts: Sequence[str], _cfg: LLM_Config) -> list[list[float]]:
        batch = list(texts)
        calls.append(batch)
        return [[float((idx + i + 1) % 7 + 1) for i in range(dims)] for idx, _ in enumerate(batch)]

    return _embed, calls


def test_normalize_and_truncate_vector_validation() -> None:
    vec = normalize_and_truncate_vector([3.0, 4.0, 0.0, 0.0], dimensions_truncated=2, expected_dimensions=2)
    assert len(vec) == 2
    assert math.isclose(vec[0], 0.6, rel_tol=1e-6)
    assert math.isclose(vec[1], 0.8, rel_tol=1e-6)
    assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-6)

    with pytest.raises(ValueError, match="empty"):
        normalize_and_truncate_vector([])

    with pytest.raises(ValueError, match="finite"):
        normalize_and_truncate_vector([1.0, float("nan")])

    with pytest.raises(ValueError, match="bool"):
        normalize_and_truncate_vector([True, 1.0])  # type: ignore[list-item]

    with pytest.raises(ValueError, match="zero-magnitude"):
        normalize_and_truncate_vector([0.0, 0.0, 0.0])

    with pytest.raises(ValueError, match="exceeds"):
        normalize_and_truncate_vector([1.0, 2.0], dimensions_truncated=4)

    with pytest.raises(ValueError, match="expected"):
        normalize_and_truncate_vector([1.0, 2.0], expected_dimensions=4)


def test_embedding_service_genkit_client_builds_and_caches_providers() -> None:
    settings = make_test_settings(
        VERTEX_AI_API_KEY=SecretStr("fake-key"),
        VERTEX_AI_PROJECT_ID="test-proj",
        VERTEX_AI_LOCATION="us-central1",
    )
    svc = EmbeddingService(client=MagicMock(), llm_config_service=MagicMock(), settings=settings)

    ollama_cfg = LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model="embeddinggemma-2:270m",
        url="http://m5.local.:11434",
        dimensions=768,
    )
    ai1, ref1 = svc._get_or_create_genkit_client(ollama_cfg)
    ai2, ref2 = svc._get_or_create_genkit_client(ollama_cfg)
    assert ai1 is ai2
    assert ref1 == "ollama/embeddinggemma-2:270m"
    assert ref2 == ref1

    google_cfg = LLM_Config(
        tag="embedding-cloud",
        provider="googleai",
        model="gemini-embedding-001",
        api_key="test-google-key",
        dimensions=768,
    )
    ai_g, ref_g = svc._get_or_create_genkit_client(google_cfg)
    assert ai_g is not ai1
    assert ref_g.name == "googleai/gemini-embedding-001"

    vertex_cfg = LLM_Config(
        tag="embedding-vertex",
        provider="vertexai",
        model="gemini-embedding-001",
        api_key="test-vertex-key",
        dimensions=768,
        location="us-central1",
    )
    ai_v, ref_v = svc._get_or_create_genkit_client(vertex_cfg)
    assert ai_v is not ai_g
    assert ref_v.name == "vertexai/gemini-embedding-001"

    bad_cfg = LLM_Config(tag="bad", provider="unsupported_provider", model="m1")
    with pytest.raises(ValueError, match="Unsupported embedding provider"):
        svc._get_or_create_genkit_client(bad_cfg)


def test_compute_vectors_async_and_sync_with_truncation_and_error_checks() -> None:
    cfg = LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model="embeddinggemma-2:270m",
        url="http://m5.local.:11434",
        dimensions=8,
        dimensions_truncated=4,
    )
    embed_fn, embed_calls = _deterministic_embed_fn(dims=8)
    svc = EmbeddingService(
        client=MagicMock(),
        llm_config_service=MagicMock(),
        settings=make_test_settings(),
        embed_fn=embed_fn,
    )

    assert asyncio.run(svc.compute_vectors([], cfg)) == []
    assert svc.compute_vectors_sync([], cfg) == []
    assert embed_calls == []

    texts = [
        "DICOM Element (0018,0050) SliceThickness: Slice Thickness",
        "DICOM CIOD (ct-image) [CT]: CT Image",
    ]
    async_vecs = asyncio.run(svc.compute_vectors(texts, cfg))
    sync_vecs = svc.compute_vectors_sync(texts, cfg)
    assert len(embed_calls) == 2
    assert len(async_vecs) == 2
    assert async_vecs == sync_vecs
    for vec in async_vecs:
        assert len(vec) == 4
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-6)

    bad_svc = EmbeddingService(
        client=MagicMock(),
        llm_config_service=MagicMock(),
        settings=make_test_settings(),
        embed_fn=lambda _t, _c: [[1.0, 0.0, 0.0, 0.0]],
    )
    with pytest.raises(RuntimeError, match="returned 1 vectors for 2 input texts"):
        asyncio.run(bad_svc.compute_vectors(texts, cfg))
    with pytest.raises(RuntimeError, match="returned 1 vectors for 2 input texts"):
        bad_svc.compute_vectors_sync(texts, cfg)


def test_resolve_embedding_config_sync_scopes_test_group_and_handles_missing() -> None:
    cfg = LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model="embeddinggemma-2:270m",
        url="http://m5.local.:11434",
        dimensions=768,
    )
    mock_llm_svc = MagicMock()
    mock_llm_svc.get_llm_config_by_tag_sync.return_value = cfg
    svc = EmbeddingService(
        client=MagicMock(),
        llm_config_service=mock_llm_svc,
        settings=make_test_settings(),
    )

    override = LLM_Config(tag="custom", provider="ollama", model="custom-embed", dimensions=256)
    assert svc.resolve_embedding_config_sync(config_override=override) is override
    mock_llm_svc.get_llm_config_by_tag_sync.assert_not_called()

    resolved = svc.resolve_embedding_config_sync(tag="embedding-v1", test_id=" test_emb ")
    assert resolved is cfg
    mock_llm_svc.get_llm_config_by_tag_sync.assert_called_once_with(
        "embedding-v1",
        group_id=None,
        group_code="GOSMART_HEALTH__TEST_EMB",
        group_name="GoSmart Health",
        test_id="test_emb",
    )

    mock_llm_svc.get_llm_config_by_tag_sync.return_value = None
    with pytest.raises(LookupError, match="Active LLM_Config"):
        svc.resolve_embedding_config_sync(tag="missing-tag")
