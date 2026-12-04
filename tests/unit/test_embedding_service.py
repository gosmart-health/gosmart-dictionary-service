"""Unit tests for runtime EmbeddingService vector computation and LLM_Config resolution."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from genkit_google_genai import EmbeddingConfig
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


def test_embedding_service_genkit_client_builds_and_caches_providers() -> None:
    settings = make_test_settings(
        GOOGLE_AI_API_KEY=SecretStr("fake-google-ai-key"),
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
        model="gemini-embedding-2",
        api_key="",
        dimensions=768,
    )
    ai_g, ref_g = svc._get_or_create_genkit_client(google_cfg)
    ai_g2, _ = svc._get_or_create_genkit_client(google_cfg)
    assert ai_g is not ai1
    assert ai_g is ai_g2
    assert ref_g.name == "googleai/gemini-embedding-2"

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


def test_googleai_gemini_embedding_2_task_types_title_and_dimensions(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded_calls: list[dict[str, Any]] = []

    async def fake_embed_many(*, embedder: Any, content: list[str], config: Any = None) -> list[Any]:
        recorded_calls.append({"embedder": embedder, "content": list(content), "config": config})
        dim = getattr(config, "output_dimensionality", None) or 768
        return [
            SimpleNamespace(embedding=[float((idx + 1) % 5 + 1) for _ in range(dim)]) for idx, _ in enumerate(content)
        ]

    fake_ai = MagicMock()
    fake_ai.embed_many = AsyncMock(side_effect=fake_embed_many)

    cfg = LLM_Config(
        tag="embedding-v1",
        provider="googleai",
        model="gemini-embedding-2",
        dimensions=768,
    )
    svc = EmbeddingService(
        client=MagicMock(),
        llm_config_service=MagicMock(),
        settings=make_test_settings(GOOGLE_AI_API_KEY=SecretStr("studio-key")),
    )
    monkeypatch.setattr(svc, "_get_or_create_genkit_client", lambda _cfg: (fake_ai, "googleai/gemini-embedding-2"))

    q_vec = asyncio.run(svc.embed_query("acute pneumonia", cfg))
    assert len(q_vec) == 768
    assert math.isclose(math.sqrt(sum(v * v for v in q_vec)), 1.0, rel_tol=1e-6)
    assert recorded_calls[-1]["content"] == ["acute pneumonia"]
    assert isinstance(recorded_calls[-1]["config"], EmbeddingConfig)
    assert recorded_calls[-1]["config"].task_type == "RETRIEVAL_QUERY"
    assert recorded_calls[-1]["config"].output_dimensionality == 768
    assert recorded_calls[-1]["config"].title is None

    d_vec = asyncio.run(svc.embed_document("SNOMED 233604007 Pneumonia", cfg, title="Clinical Concept"))
    assert len(d_vec) == 768
    assert recorded_calls[-1]["content"] == ["SNOMED 233604007 Pneumonia"]
    assert recorded_calls[-1]["config"].task_type == "RETRIEVAL_DOCUMENT"
    assert recorded_calls[-1]["config"].output_dimensionality == 768
    assert recorded_calls[-1]["config"].title == "Clinical Concept"

    # Mixed titles batch splits by title and reassembles results in original order
    batch_vecs = asyncio.run(
        svc.compute_vectors(
            ["text A", "text B", "text C"],
            cfg,
            task_type="RETRIEVAL_DOCUMENT",
            titles=["Doc 1", None, "Doc 1"],
        )
    )
    assert len(batch_vecs) == 3
    last_two = recorded_calls[-2:]
    assert sorted(c["content"] for c in last_two) == [["text A", "text C"], ["text B"]]
    assert {c["config"].title for c in last_two} == {"Doc 1", None}


def test_ollama_applies_query_and_document_prompt_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded_contents: list[list[str]] = []

    async def fake_embed_many(*, embedder: Any, content: list[str], config: Any = None) -> list[Any]:
        del embedder, config
        recorded_contents.append(list(content))
        return [SimpleNamespace(embedding=[1.0, 2.0, 3.0, 4.0]) for _ in content]

    fake_ai = MagicMock()
    fake_ai.embed_many = AsyncMock(side_effect=fake_embed_many)

    cfg = LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model="embeddinggemma-2:270m",
        url="http://localhost:11434",
        dimensions=4,
    )
    svc = EmbeddingService(client=MagicMock(), llm_config_service=MagicMock(), settings=make_test_settings())
    monkeypatch.setattr(svc, "_get_or_create_genkit_client", lambda _cfg: (fake_ai, "ollama/embeddinggemma-2:270m"))

    asyncio.run(svc.embed_query("CT Chest", cfg))
    asyncio.run(svc.embed_document("Slice Thickness", cfg, title="DICOM Element"))
    asyncio.run(svc.embed_document("Untitled content", cfg))

    assert recorded_contents == [
        ["task: search result | query: CT Chest"],
        ["title: DICOM Element | text: Slice Thickness"],
        ["title: none | text: Untitled content"],
    ]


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

    with pytest.raises(ValueError, match="titles length"):
        asyncio.run(svc.compute_vectors(texts, cfg, titles=["only one title"]))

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
        provider="googleai",
        model="gemini-embedding-2",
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
