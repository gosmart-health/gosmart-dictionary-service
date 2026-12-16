"""Unit tests for SearchService (mocked Neo4j, EmbeddingService, and ClinicalNLUService)."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Sequence

import pytest

from gosmart_dictionary_service.model.llm_config import LLM_Config
from gosmart_dictionary_service.model.search import (
    MatchSource,
    NLUIntent,
    RelationDirection,
    ResponseFormat,
    SearchEntityType,
    build_drilldown_url,
    normalize_entity_types,
)
from gosmart_dictionary_service.service.nlu_service import ClinicalNLUService
from gosmart_dictionary_service.service.search_service import (
    _CONCEPT_FULLTEXT_CYPHER,
    _DICOM_ELEMENT_FULLTEXT_CYPHER,
    _DICOM_STRUCTURE_FULLTEXT_CYPHER,
    _DICOM_STRUCTURE_RELATED_CYPHER,
    _LOOKUP_DICOM_BY_ID_CYPHER,
    _LOOKUP_DICOM_STRUCTURE_BY_CODE_CYPHER,
    SearchService,
    _build_dicom_candidate_embedding_text,
    _compute_fulltext_index_limit,
    build_dicom_structure_lucene_query,
    build_lucene_query,
    cosine_similarity,
)


class _FakeNeo4jClient:
    """In-memory query dispatcher for unit-testing SearchService without a live database."""

    def __init__(self, responses: Dict[str, List[Dict[str, Any]]]) -> None:
        self.responses = responses
        self.calls: List[tuple[str, Dict[str, Any]]] = []

    async def execute_query(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        database: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        del database
        params = dict(parameters or {})
        self.calls.append((query, params))
        for marker, rows in self.responses.items():
            if marker in query:
                return list(rows)
        return []


class _FakeLLMConfigService:
    def __init__(self, config: Optional[LLM_Config]) -> None:
        self._config = config

    async def get_llm_config_by_tag(self, tag: str, *, group_code: str = "") -> Optional[LLM_Config]:
        del tag, group_code
        return self._config


class _FakeEmbeddingService:
    def __init__(
        self,
        *,
        vectors_by_substring: Optional[Dict[str, List[float]]] = None,
        fail: bool = False,
    ) -> None:
        self._vectors_by_substring = vectors_by_substring or {}
        self._fail = fail
        self.calls: List[List[str]] = []
        self.task_types: List[str] = []

    async def compute_vectors(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        titles: Optional[Sequence[Optional[str]]] = None,
    ) -> List[List[float]]:
        del config, titles
        self.calls.append(list(texts))
        self.task_types.append(task_type)
        if self._fail:
            raise RuntimeError("Ollama connection refused")
        out: List[List[float]] = []
        for text in texts:
            matched: Optional[List[float]] = None
            for needle, vec in self._vectors_by_substring.items():
                if needle.lower() in text.lower():
                    matched = vec
                    break
            out.append(matched if matched is not None else [0.1, 0.9, 0.0])
        return out


def _make_dummy_llm_config() -> LLM_Config:
    return LLM_Config(
        tag="embedding-v1",
        provider="ollama",
        model="embeddinggemma-2:270m",
        url="http://localhost:11434",
        dimensions=3,
    )


def test_lucene_escaping_and_cosine_helpers() -> None:
    assert build_lucene_query("mg/dL") == r"mg\/dL"
    assert build_lucene_query("(0018,0050)") == r"\(0018,0050\)"
    assert build_lucene_query("acute pneumonia?") == r"acute pneumonia\?"
    assert build_lucene_query("CT AND MR OR NOT contrast") == "CT and MR or not contrast"
    assert build_lucene_query("   ") == ""

    assert build_dicom_structure_lucene_query("CT") == "name:(CT)^4 CT"
    assert (
        build_dicom_structure_lucene_query("Patient Study")
        == 'name:("Patient Study")^6 name:(Patient Study)^3 (Patient Study)'
    )
    assert build_dicom_structure_lucene_query("   ") == ""

    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([], []) == 0.0


def test_normalize_entity_types_aliases() -> None:
    clinical = normalize_entity_types(["clinical"])
    assert clinical == [SearchEntityType.CONCEPT]

    dicom = normalize_entity_types(["dicom"])
    assert dicom is not None
    assert SearchEntityType.DICOM_ELEMENT in dicom
    assert SearchEntityType.DICOM_CIOD in dicom

    explicit = normalize_entity_types([SearchEntityType.CONCEPT, "DicomElement", "Concept"])
    assert explicit == [SearchEntityType.CONCEPT, SearchEntityType.DICOM_ELEMENT]


def test_search_clinical_parent_convergence_and_embedding_rerank() -> None:
    fake_client = _FakeNeo4jClient(
        {
            "concept_fulltext_idx": [
                {
                    "id": "cid-aspiration",
                    "vocabulary_id": "SNOMED",
                    "code": "35031000119100",
                    "display": "Acute aspiration pneumonia",
                    "system_uri": "http://snomed.info/sct",
                    "coding_macro": "http://snomed.info/sct|35031000119100|Acute aspiration pneumonia",
                    "domain_id": "Condition",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": ["Acute aspiration pneumonia (disorder)"],
                    "lexical_score": 16.0,
                },
                {
                    "id": "cid-cocci",
                    "vocabulary_id": "SNOMED",
                    "code": "184431000119108",
                    "display": "Acute pneumonia caused by coccidioidomycosis",
                    "system_uri": "http://snomed.info/sct",
                    "coding_macro": (
                        "http://snomed.info/sct|184431000119108|Acute pneumonia caused by coccidioidomycosis"
                    ),
                    "domain_id": "Condition",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": [],
                    "lexical_score": 15.0,
                },
            ],
            "count(DISTINCT sid) AS convergence": [
                {
                    "id": "cid-pneumonia",
                    "vocabulary_id": "SNOMED",
                    "code": "233604007",
                    "display": "Pneumonia",
                    "system_uri": "http://snomed.info/sct",
                    "coding_macro": "http://snomed.info/sct|233604007|Pneumonia",
                    "domain_id": "Condition",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": ["Pneumonia (disorder)"],
                    "convergence": 2,
                }
            ],
            "collect(DISTINCT r.relationship_id": [
                {"id": "cid-pneumonia", "attrs": ["Has finding site: Structure of parenchyma of lung"]},
                {"id": "cid-aspiration", "attrs": []},
                {"id": "cid-cocci", "attrs": []},
            ],
        }
    )
    fake_emb = _FakeEmbeddingService(
        vectors_by_substring={
            "233604007": [0.99, 0.14, 0.0],  # Canonical parent semantically closest!
            "35031000119100": [0.50, 0.86, 0.0],
            "184431000119108": [0.30, 0.95, 0.0],
            "acute pneumonia": [1.0, 0.0, 0.0],
        }
    )
    svc = SearchService(client=fake_client, embedding_service=fake_emb)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    resp = asyncio.run(
        svc.search(
            "acute pneumonia",
            entity_types=[SearchEntityType.CONCEPT],
            expand_with_llm=False,
            limit=5,
        )
    )

    assert resp.nlu.intent == NLUIntent.SEARCH
    assert resp.warnings == []
    assert resp.total_hits == 3
    assert resp.hits[0].coding.code == "233604007"
    assert MatchSource.IS_A_PARENT in resp.hits[0].match_sources
    assert MatchSource.HYBRID in resp.hits[0].match_sources
    vec_score = resp.hits[0].vector_score
    assert vec_score is not None
    assert vec_score > 0.95

    # Verify FHIR and Compact projections
    fhir_wire = resp.to_wire(ResponseFormat.FHIR)
    assert fhir_wire["hits"][0]["coding"]["system"] == "http://snomed.info/sct"
    compact_wire = resp.to_wire(ResponseFormat.COMPACT)
    assert compact_wire["hits"][0]["macro"] == "http://snomed.info/sct|233604007|Pneumonia"
    assert "nlu" not in compact_wire
    assert fake_emb.task_types == ["RETRIEVAL_QUERY", "RETRIEVAL_DOCUMENT"]


def test_search_graceful_fallback_when_embedding_provider_offline() -> None:
    fake_client = _FakeNeo4jClient(
        {
            "concept_fulltext_idx": [
                {
                    "id": "cid-1",
                    "vocabulary_id": "SNOMED",
                    "code": "233604007",
                    "display": "Pneumonia",
                    "system_uri": "http://snomed.info/sct",
                    "coding_macro": "http://snomed.info/sct|233604007|Pneumonia",
                    "domain_id": "Condition",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": [],
                    "lexical_score": 14.5,
                }
            ]
        }
    )
    fake_emb = _FakeEmbeddingService(fail=True)
    svc = SearchService(client=fake_client, embedding_service=fake_emb)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    resp = asyncio.run(
        svc.search(
            "pneumonia",
            entity_types=[SearchEntityType.CONCEPT],
            rerank_with_embeddings=True,
            expand_with_llm=False,
        )
    )

    assert resp.total_hits == 1
    assert resp.hits[0].coding.code == "233604007"
    assert resp.hits[0].vector_score is None
    assert len(resp.warnings) == 1
    assert "falling back" in resp.warnings[0].lower()


def test_search_related_lookup_aggregates_forward_reverse_and_shared_axes() -> None:
    fake_client = _FakeNeo4jClient(
        {
            "OPTIONAL MATCH (c)-[:BELONGS_TO_SYSTEM]->(cs:CodeSystem)": [
                {
                    "id": "cid-loinc-seed",
                    "vocabulary_id": "LOINC",
                    "code": "87279-6",
                    "display": "CT Chest for screening",
                    "system_uri": "http://loinc.org",
                    "system_version": "LOINC 2.82",
                    "coding_macro": "http://loinc.org|87279-6|CT Chest for screening",
                    "domain_id": "Procedure",
                    "concept_class_id": "Clinical Observation",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": [],
                }
            ],
            "'forward' AS direction": [
                {
                    "id": "cid-axis-ct",
                    "direction": "forward",
                    "rel_type": "HAS_ATTRIBUTE",
                    "relationship_id": "Has method",
                    "vocabulary_id": "LOINC",
                    "code": "LP6207-7",
                    "display": "Computed tomography",
                    "system_uri": "http://loinc.org",
                    "domain_id": "Observation",
                    "standard_concept": None,
                    "invalid_reason": None,
                }
            ],
            "'reverse' AS direction": [
                {
                    "id": "cid-panel",
                    "direction": "reverse",
                    "rel_type": "HAS_ATTRIBUTE",
                    "relationship_id": "Panel contains",
                    "vocabulary_id": "LOINC",
                    "code": "PANEL-1",
                    "display": "Chest CT Screening Panel",
                    "system_uri": "http://loinc.org",
                    "domain_id": "Procedure",
                    "standard_concept": "S",
                    "invalid_reason": None,
                }
            ],
            "count(DISTINCT axis) AS shared_count": [
                {
                    "id": "cid-sibling-ct",
                    "shared_count": 3,
                    "shared_axes": ["Computed tomography", "Chest", "Doc"],
                    "vocabulary_id": "LOINC",
                    "code": "24627-2",
                    "display": "CT Chest WO contrast",
                    "system_uri": "http://loinc.org",
                    "domain_id": "Procedure",
                    "standard_concept": "S",
                    "invalid_reason": None,
                }
            ],
        }
    )
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService())  # type: ignore[arg-type]

    resp = svc.search_sync(
        "Find something related to LOINC 87279-6",
        rerank_with_embeddings=False,
    )

    assert resp.nlu.intent == NLUIntent.RELATED_LOOKUP
    assert resp.total_hits == 1
    seed = resp.hits[0]
    assert seed.coding.code == "87279-6"
    assert len(seed.related) == 3

    reasons = {r.relation_reason for r in seed.related}
    assert MatchSource.HAS_ATTRIBUTE in reasons
    assert MatchSource.USED_AS_ATTRIBUTE_BY in reasons
    assert MatchSource.SHARED_ATTRIBUTE in reasons

    shared_hit = next(r for r in seed.related if r.relation_reason == MatchSource.SHARED_ATTRIBUTE)
    assert shared_hit.coding.code == "24627-2"
    assert shared_hit.direction == RelationDirection.BOTH
    assert "Computed tomography" in shared_hit.shared_axes


def test_exact_code_triggers_reverse_lookup_llm_expansion_and_discounted_hybrid_discovery() -> None:
    """Verify full pipeline: NLU -> exact 1.0 hit -> reverse-lookup rewrite -> LLM phrases -> Clinical+DICOM < 1.0."""
    seed_concept = {
        "id": "cid-loinc-87279",
        "vocabulary_id": "LOINC",
        "code": "87279-6",
        "display": "CT Chest for screening",
        "system_uri": "http://loinc.org",
        "system_version": "LOINC 2.82",
        "coding_macro": "http://loinc.org|87279-6|CT Chest for screening",
        "domain_id": "Procedure",
        "concept_class_id": "Clinical Observation",
        "standard_concept": "S",
        "invalid_reason": None,
        "is_deprecated": False,
        "synonyms": [],
        "definition": "Chest CT screening procedure",
    }
    related_clinical = {
        "id": "cid-loinc-24627",
        "vocabulary_id": "LOINC",
        "code": "24627-2",
        "display": "CT Chest WO contrast",
        "system_uri": "http://loinc.org",
        "coding_macro": "http://loinc.org|24627-2|CT Chest WO contrast",
        "domain_id": "Procedure",
        "concept_class_id": "Clinical Observation",
        "standard_concept": "S",
        "invalid_reason": None,
        "is_deprecated": False,
        "synonyms": [],
        "lexical_score": 14.0,
    }
    dicom_elem_lex = {
        "id": "dicom-00180050",
        "entity_type": "DicomElement",
        "tag": "(0018,0050)",
        "tag_hex": "00180050",
        "keyword": "SliceThickness",
        "name": "Slice Thickness",
        "vr": "DS",
        "vm": "1",
        "is_retired": False,
        "description": "Nominal reconstructed slice thickness, in mm.",
        "system_uri": "http://gosmart.health/terminology/dicom-tag",
        "coding_macro": "http://gosmart.health/terminology/dicom-tag|00180050|Slice Thickness",
        "lexical_score": 11.5,
    }

    fake_client = _FakeNeo4jClient(
        {
            "collect(DISTINCT cs.vocabulary_id) AS code_systems": [
                {"code_systems": ["LOINC", "SNOMED", "ICD10CM"], "has_dicom": True}
            ],
            "MATCH (c:Concept {vocabulary_id: $vocab, code: $code})": [seed_concept],
            "concept_fulltext_idx": [
                {**seed_concept, "lexical_score": 18.0},  # Must NOT overwrite deterministic 1.0 hit!
                related_clinical,
            ],
            "dicom_element_fulltext_idx": [dicom_elem_lex],
        }
    )
    fake_emb = _FakeEmbeddingService(
        vectors_by_substring={
            "ct chest": [0.95, 0.31, 0.0],
            "thoracic": [0.93, 0.36, 0.0],
            "24627-2": [0.92, 0.39, 0.0],
            "0018,0050": [0.91, 0.41, 0.0],
        }
    )
    nlu = ClinicalNLUService(
        client=fake_client,  # type: ignore[arg-type]
        synthesize_fn=lambda seed, ctx, cfg, n: [
            "thoracic computed tomography screening",
            "chest CT slice thickness",
        ],
    )
    svc = SearchService(client=fake_client, embedding_service=fake_emb, nlu_service=nlu)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    resp = svc.search_sync("LOINC 87279-6", limit=10)

    assert resp.warnings == []
    assert resp.nlu.rewritten_query == "CT Chest for screening"
    assert resp.nlu.synthesized_phrases == [
        "thoracic computed tomography screening",
        "chest CT slice thickness",
    ]
    assert resp.total_hits == 3

    # 1) Deterministic exact code stays #1 at probability 1.0
    exact_hit = resp.hits[0]
    assert exact_hit.coding.code == "87279-6"
    assert exact_hit.score == 1.0
    assert exact_hit.match_sources == [MatchSource.EXACT_CODE]

    # 2) Discovered Clinical + DICOM items aggregated beneath at discounted scores (<= 0.85)
    discovered_by_code = {h.coding.code: h for h in resp.hits[1:]}
    assert "24627-2" in discovered_by_code
    assert "00180050" in discovered_by_code

    for disc_hit in discovered_by_code.values():
        assert 0.0 < disc_hit.score <= 0.85
        assert MatchSource.LLM_EXPANSION in disc_hit.match_sources

    dicom_hit = discovered_by_code["00180050"]
    assert dicom_hit.entity_type == SearchEntityType.DICOM_ELEMENT
    assert MatchSource.FULLTEXT in dicom_hit.match_sources
    assert MatchSource.HYBRID in dicom_hit.match_sources
    assert dicom_hit.vector_score is not None and dicom_hit.vector_score > 0.90

    # Verify Two-Wave embedding batching: Wave 1 embeds primary phrase + primary docs in parallel
    # with LLM expansion; Wave 2 batch-embeds synthesized phrases and performs zero duplicate doc embeds.
    query_batches = [c for c, t in zip(fake_emb.calls, fake_emb.task_types) if t == "RETRIEVAL_QUERY"]
    doc_batches = [c for c, t in zip(fake_emb.calls, fake_emb.task_types) if t == "RETRIEVAL_DOCUMENT"]
    assert query_batches[0] == ["CT Chest for screening"]
    assert query_batches[1] == [
        "thoracic computed tomography screening",
        "chest CT slice thickness",
    ]
    flat_docs = [doc for batch in doc_batches for doc in batch]
    assert len(doc_batches) == 1
    assert len(flat_docs) == len(set(flat_docs))


def test_unknown_code_and_unloaded_schema_guardrails_in_search_service() -> None:
    fake_client = _FakeNeo4jClient(
        {
            "collect(DISTINCT cs.vocabulary_id) AS code_systems": [{"code_systems": ["LOINC"], "has_dicom": True}],
            # Concept lookup returns [] for unknown code 999999-9
        }
    )
    nlu = ClinicalNLUService(
        client=fake_client,  # type: ignore[arg-type]
        synthesize_fn=lambda seed, ctx, cfg, n: ["should never execute"],
    )
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService(), nlu_service=nlu)  # type: ignore[arg-type]

    # 1) Unknown code in loaded LOINC schema -> skipped, zero full-text calls
    resp_unknown = svc.search_sync("LOINC 999999-9")
    assert resp_unknown.total_hits == 0
    assert any("999999-9" in w and "not found" in w for w in resp_unknown.warnings)
    assert not any("concept_fulltext_idx" in q for q, _ in fake_client.calls)

    # 2) Unloaded schema (SNOMED on a DICOM+LOINC demo DB) -> user alerted dynamically
    resp_unloaded = svc.search_sync("SNOMED 233604007")
    assert resp_unloaded.total_hits == 0
    assert resp_unloaded.nlu.unsupported_vocabularies == ["SNOMED"]
    assert any("SNOMED" in w and "DICOM, LOINC" in w for w in resp_unloaded.warnings)


def test_inspect_entity_builds_neighborhood_nodes_and_edges_for_concept_and_dicom() -> None:
    fake_client = _FakeNeo4jClient(
        {
            "MATCH (c:Concept {id: $node_id})": [
                {
                    "id": "uuid-loinc-87279-6",
                    "vocabulary_id": "LOINC",
                    "code": "87279-6",
                    "display": "CT Chest for screening",
                    "system_uri": "http://loinc.org",
                    "coding_macro": "http://loinc.org|87279-6|CT Chest for screening",
                    "domain_id": "Measurement",
                    "concept_class_id": "Rad",
                    "standard_concept": "S",
                    "invalid_reason": None,
                    "is_deprecated": False,
                    "synonyms": ["Screening chest CT"],
                }
            ],
            "RETURN dst.id AS id": [
                {
                    "id": "uuid-snomed-169069000",
                    "rel_type": "MAPS_TO",
                    "relationship_id": "Maps to",
                    "equivalence": "equivalent",
                    "vocabulary_id": "SNOMED",
                    "code": "169069000",
                    "display": "Computed tomography of chest",
                    "system_uri": "http://snomed.info/sct",
                    "coding_macro": "http://snomed.info/sct|169069000|Computed tomography of chest",
                    "domain_id": "Procedure",
                    "concept_class_id": "Procedure",
                    "standard_concept": "S",
                    "invalid_reason": None,
                }
            ],
            "n.ciod_id = $code": [
                {
                    "id": "uuid-mod-image-plane",
                    "entity_type": "DicomModule",
                    "code": "image-plane",
                    "name": "Image Plane",
                    "description": "Specifies spatial orientation of slices.",
                    "system_uri": "http://gosmart.health/terminology/dicom-module",
                }
            ],
            "IMPLEMENTS_CIOD": [
                {
                    "id": "uuid-elem-00180050",
                    "entity_type": "DicomElement",
                    "direction": "forward",
                    "relationship_id": "USES_ELEMENT",
                    "code": "00180050",
                    "display": "Slice Thickness",
                    "system_uri": "http://gosmart.health/terminology/dicom-tag",
                    "extra_props": {
                        "tag": "(0018,0050)",
                        "keyword": "SliceThickness",
                        "vr": "DS",
                        "requirement_type": "2",
                    },
                }
            ],
        }
    )
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService())  # type: ignore[arg-type]

    # 1) Inspect Clinical Concept by deterministic UUIDv5 id
    concept_nb = svc.inspect_entity_sync(node_id="uuid-loinc-87279-6")
    assert concept_nb is not None
    assert concept_nb.seed.coding.code == "87279-6"
    assert "id=uuid-loinc-87279-6" in concept_nb.drilldown_url
    assert len(concept_nb.nodes) == 2
    assert len(concept_nb.edges) == 1
    assert concept_nb.edges[0].source_id == "uuid-loinc-87279-6"
    assert concept_nb.edges[0].target_id == "uuid-snomed-169069000"
    assert concept_nb.edges[0].predicate == "Maps to"

    # 2) Inspect DICOM Module by entity_type + code
    mod_nb = svc.inspect_entity_sync(entity_type=SearchEntityType.DICOM_MODULE, code="image-plane")
    assert mod_nb is not None
    assert mod_nb.seed.entity_type == SearchEntityType.DICOM_MODULE
    assert mod_nb.seed.coding.code == "image-plane"
    assert len(mod_nb.nodes) == 2
    assert len(mod_nb.edges) == 1
    assert mod_nb.edges[0].predicate == "USES_ELEMENT"
    assert mod_nb.edges[0].properties.get("requirement_type") == "2"

    # 3) Drilldown URL helper formatting
    url = build_drilldown_url(
        node_id="abc-123", entity_type=SearchEntityType.CONCEPT, vocabulary="LOINC", code="87279-6"
    )
    assert url.startswith("/explore?")
    assert "vocab=LOINC" in url


def test_cypher25_search_queries_use_native_search_clause() -> None:
    for query, idx_name in (
        (_CONCEPT_FULLTEXT_CYPHER, "concept_fulltext_idx"),
        (_DICOM_ELEMENT_FULLTEXT_CYPHER, "dicom_element_fulltext_idx"),
        (_DICOM_STRUCTURE_FULLTEXT_CYPHER, "dicom_structure_fulltext_idx"),
    ):
        assert "CALL db.index." not in query
        assert "SEARCH " in query
        assert f"FULLTEXT INDEX {idx_name}" in query
        assert "LIMIT $index_limit" in query
        assert "SCORE AS score" in query


def test_dicom_queries_use_dynamic_modality_lookup() -> None:
    for query, expr in (
        (_LOOKUP_DICOM_BY_ID_CYPHER, "properties(n)['modality']"),
        (_LOOKUP_DICOM_STRUCTURE_BY_CODE_CYPHER, "properties(n)['modality']"),
        (_DICOM_STRUCTURE_FULLTEXT_CYPHER, "properties(n)['modality']"),
        (_DICOM_STRUCTURE_RELATED_CYPHER, "properties(s)['modality']"),
    ):
        assert ".modality" not in query
        assert expr in query


def test_compute_fulltext_index_limit_headroom_scaling() -> None:
    assert _compute_fulltext_index_limit(0) == 250
    assert _compute_fulltext_index_limit(40) == 250
    assert _compute_fulltext_index_limit(100) == 500
    assert _compute_fulltext_index_limit(40, has_filters=True) == 2_500
    assert _compute_fulltext_index_limit(200, has_filters=True) == 5_000
    assert _compute_fulltext_index_limit(40, test_id="test_case") == 20_000
    assert _compute_fulltext_index_limit(10_000, test_id="test_case") == 100_000


def test_search_passes_index_limit_for_clinical_and_dicom_fulltext() -> None:
    fake_client = _FakeNeo4jClient({})
    nlu = ClinicalNLUService(client=fake_client, synthesize_fn=lambda *_: [])  # type: ignore[arg-type]
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService(), nlu_service=nlu)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    # Unfiltered clinical search (limit=10 -> per_phrase_limit=20 -> candidate_limit=100 -> index_limit=500)
    svc.search_sync(
        "acute pneumonia",
        entity_types=[SearchEntityType.CONCEPT],
        rerank_with_embeddings=False,
        expand_with_llm=False,
        limit=10,
    )
    concept_calls = [(q, p) for q, p in fake_client.calls if "concept_fulltext_idx" in q]
    assert len(concept_calls) == 1
    assert concept_calls[0][1]["index_limit"] == 500

    # Filtered clinical search with vocabulary + test_id scales headroom up
    fake_client.calls.clear()
    svc.search_sync(
        "acute pneumonia",
        entity_types=[SearchEntityType.CONCEPT],
        vocabularies=["LOINC"],
        rerank_with_embeddings=False,
        expand_with_llm=False,
        limit=10,
        test_id="unit_test_isolation",
    )
    concept_calls = [(q, p) for q, p in fake_client.calls if "concept_fulltext_idx" in q]
    assert len(concept_calls) == 1
    assert concept_calls[0][1]["index_limit"] == 20_000

    # DICOM element + structure subset passes index_limit to both full-text queries
    fake_client.calls.clear()
    svc.search_sync(
        "slice thickness",
        entity_types=[SearchEntityType.DICOM_ELEMENT, SearchEntityType.DICOM_MODULE],
        rerank_with_embeddings=False,
        expand_with_llm=False,
        limit=5,
    )
    elem_calls = [(q, p) for q, p in fake_client.calls if "dicom_element_fulltext_idx" in q]
    struct_calls = [(q, p) for q, p in fake_client.calls if "dicom_structure_fulltext_idx" in q]
    assert len(elem_calls) == 1
    assert elem_calls[0][1]["index_limit"] == 250
    assert len(struct_calls) == 1
    assert struct_calls[0][1]["index_limit"] == 2_500


def test_build_dicom_candidate_embedding_text_covers_all_entity_types() -> None:
    elem_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomElement",
            "tag": "(0018,0050)",
            "keyword": "SliceThickness",
            "vr": "DS",
            "name": "Slice Thickness",
            "description": "Nominal reconstructed slice thickness, in mm.",
        }
    )
    assert elem_txt == (
        "DICOM Element (0018,0050) SliceThickness [DS]: Slice Thickness | Nominal reconstructed slice thickness, in mm."
    )

    sop_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomSOPClass",
            "sop_class_uid": "1.2.840.10008.5.1.4.1.1.2",
            "ciod_name": "CT Image",
            "modality": "CT",
            "name": "CT Image Storage",
        }
    )
    assert sop_txt == "DICOM SOP Class 1.2.840.10008.5.1.4.1.1.2 (CT Image, Modality CT): CT Image Storage"

    ciod_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomCIOD",
            "ciod_id": "ct-image",
            "modality": "CT",
            "name": "CT Image",
            "description": "Computed Tomography Image IOD.",
        }
    )
    assert ciod_txt == "DICOM CIOD (ct-image, Modality CT): CT Image | Computed Tomography Image IOD."

    mod_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomModule",
            "module_id": "image-plane",
            "name": "Image Plane",
            "description": "Specifies spatial slice geometry.",
        }
    )
    assert mod_txt == "DICOM Module (image-plane): Image Plane | Specifies spatial slice geometry."

    macro_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomMacro",
            "macro_id": "pixel-measures",
            "name": "Pixel Measures",
        }
    )
    assert macro_txt == "DICOM Macro (pixel-measures): Pixel Measures"

    conf_txt = _build_dicom_candidate_embedding_text(
        {
            "entity_type": "DicomConfidentialityProfile",
            "tag": "(0010,0010)",
            "attribute_id": "00100010",
            "basic_profile": "Z",
            "name": "Patient's Name",
        }
    )
    assert conf_txt == "DICOM PS3.15 Confidentiality Profile (0010,0010) [00100010] (Basic Profile Z): Patient's Name"


def test_search_dicom_hybrid_lucene_in_memory_rerank_llm_expansion_and_fallback() -> None:
    elem_row = {
        "id": "dicom-elem-00100010",
        "entity_type": "DicomElement",
        "tag": "(0010,0010)",
        "tag_hex": "00100010",
        "keyword": "PatientName",
        "name": "Patient's Name",
        "vr": "PN",
        "vm": "1",
        "is_retired": False,
        "description": "Patient's full name.",
        "system_uri": "http://gosmart.health/terminology/dicom-tag",
        "coding_macro": "http://gosmart.health/terminology/dicom-tag|00100010|Patient's Name",
        "lexical_score": 15.0,
    }
    conf_row = {
        "id": "dicom-conf-00100010",
        "entity_type": "DicomConfidentialityProfile",
        "code": "00100010",
        "attribute_id": "00100010",
        "tag": "(0010,0010)",
        "basic_profile": "Z",
        "name": "Patient's Name",
        "system_uri": "http://gosmart.health/terminology/dicom-confidentiality-profile",
        "lexical_score": 12.0,
    }
    fake_client = _FakeNeo4jClient(
        {
            "collect(DISTINCT cs.vocabulary_id) AS code_systems": [{"code_systems": [], "has_dicom": True}],
            "dicom_element_fulltext_idx": [elem_row],
            "dicom_structure_fulltext_idx": [conf_row],
        }
    )
    fake_emb = _FakeEmbeddingService(
        vectors_by_substring={
            "de-identify": [1.0, 0.0, 0.0],
            "anonymize": [0.98, 0.19, 0.0],
            "confidentiality profile": [0.99, 0.10, 0.0],
            "dicom element": [0.35, 0.93, 0.0],
        }
    )
    nlu = ClinicalNLUService(
        client=fake_client,  # type: ignore[arg-type]
        synthesize_fn=lambda *_args: ["anonymize patient name tag"],
    )
    svc = SearchService(client=fake_client, embedding_service=fake_emb, nlu_service=nlu)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    resp = svc.search_sync(
        "de-identify patient name",
        entity_types=["dicom"],
        expand_with_llm=True,
        rerank_with_embeddings=True,
        limit=5,
    )
    assert resp.warnings == []
    assert resp.total_hits == 2
    # Confidentiality profile ranks #1 via semantic vector reranking despite lower raw BM25 score
    assert resp.hits[0].entity_type == SearchEntityType.DICOM_CONFIDENTIALITY_PROFILE
    assert resp.hits[0].properties.get("basic_profile") == "Z"
    assert MatchSource.FULLTEXT in resp.hits[0].match_sources
    assert MatchSource.HYBRID in resp.hits[0].match_sources
    assert MatchSource.LLM_EXPANSION in resp.hits[0].match_sources

    # Verify Two-Wave candidate_vec_cache prevented re-embedding DICOM candidates on the 2nd phrase:
    # Wave 1 embeds primary query + the 2 unique DICOM candidates; Wave 2 embeds synthesized query;
    # zero extra document embedding calls!
    assert len(fake_emb.calls) == 3
    query_batches = [c for c, t in zip(fake_emb.calls, fake_emb.task_types) if t == "RETRIEVAL_QUERY"]
    doc_batches = [c for c, t in zip(fake_emb.calls, fake_emb.task_types) if t == "RETRIEVAL_DOCUMENT"]
    assert query_batches == [["de-identify patient name"], ["anonymize patient name tag"]]
    assert len(doc_batches) == 1
    assert len(doc_batches[0]) == 2

    # Graceful fallback when embedding service fails
    failing_svc = SearchService(
        client=fake_client,  # type: ignore[arg-type]
        embedding_service=_FakeEmbeddingService(fail=True),  # type: ignore[arg-type]
        nlu_service=nlu,
    )
    failing_svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]
    fb_resp = failing_svc.search_sync(
        "de-identify patient name",
        entity_types=["dicom"],
        expand_with_llm=False,
        rerank_with_embeddings=True,
        limit=5,
    )
    assert fb_resp.total_hits == 2
    assert fb_resp.hits[0].entity_type == SearchEntityType.DICOM_ELEMENT  # Pure BM25 order
    assert fb_resp.hits[0].vector_score is None
    assert MatchSource.HYBRID not in fb_resp.hits[0].match_sources
    assert any("falling back" in w.lower() for w in fb_resp.warnings)


def test_two_wave_overlaps_llm_with_primary_search_and_dedups_delta_candidates() -> None:
    """Wave 1 runs LLM synthesis concurrently with primary Neo4j + embedding calls; Wave 2 embeds only deltas."""
    primary_doc = {
        "id": "cid-primary-1",
        "vocabulary_id": "SNOMED",
        "code": "233604007",
        "display": "Pneumonia",
        "system_uri": "http://snomed.info/sct",
        "coding_macro": "http://snomed.info/sct|233604007|Pneumonia",
        "domain_id": "Condition",
        "concept_class_id": "Disorder",
        "standard_concept": "S",
        "invalid_reason": None,
        "synonyms": [],
        "lexical_score": 14.0,
    }
    delta_doc = {
        "id": "cid-delta-2",
        "vocabulary_id": "SNOMED",
        "code": "385093006",
        "display": "Community acquired pneumonia",
        "system_uri": "http://snomed.info/sct",
        "coding_macro": "http://snomed.info/sct|385093006|Community acquired pneumonia",
        "domain_id": "Condition",
        "concept_class_id": "Disorder",
        "standard_concept": "S",
        "invalid_reason": None,
        "synonyms": [],
        "lexical_score": 12.0,
    }

    class _TimedFakeNeo4jClient(_FakeNeo4jClient):
        async def execute_query(
            self,
            query: str,
            parameters: Optional[Dict[str, Any]] = None,
            database: Optional[str] = None,
        ) -> List[Dict[str, Any]]:
            params = dict(parameters or {})
            if "concept_fulltext_idx" in query:
                await asyncio.sleep(0.06)
                self.calls.append((query, params))
                if "alveolar" in str(params.get("lucene_query", "")).lower():
                    return [primary_doc, delta_doc]
                return [primary_doc]
            return await super().execute_query(query, parameters, database)

    class _TimedFakeEmbeddingService(_FakeEmbeddingService):
        async def compute_vectors(
            self,
            texts: Sequence[str],
            config: LLM_Config,
            *,
            task_type: str = "RETRIEVAL_DOCUMENT",
            titles: Optional[Sequence[Optional[str]]] = None,
        ) -> List[List[float]]:
            await asyncio.sleep(0.04)
            return await super().compute_vectors(texts, config, task_type=task_type, titles=titles)

    class _SlowAsyncNLUService(ClinicalNLUService):
        async def expand_phrases_async(  # type: ignore[override]
            self,
            *,
            seed_query: str,
            raw_query: str,
            normalized_query: str,
            context_notes: Sequence[str],
            max_phrases: Optional[int] = None,
            warnings: List[str],
        ) -> List[str]:
            del seed_query, raw_query, normalized_query, context_notes, max_phrases, warnings
            await asyncio.sleep(0.10)
            return ["alveolar lung infection"]

    fake_client = _TimedFakeNeo4jClient(
        {
            "collect(DISTINCT cs.vocabulary_id) AS code_systems": [{"code_systems": ["SNOMED"], "has_dicom": False}],
        }
    )
    fake_emb = _TimedFakeEmbeddingService(
        vectors_by_substring={
            "acute pneumonia": [1.0, 0.0, 0.0],
            "alveolar lung infection": [0.95, 0.31, 0.0],
            "233604007": [0.98, 0.19, 0.0],
            "385093006": [0.92, 0.39, 0.0],
        }
    )
    nlu = _SlowAsyncNLUService(client=fake_client)  # type: ignore[arg-type]
    svc = SearchService(client=fake_client, embedding_service=fake_emb, nlu_service=nlu)  # type: ignore[arg-type]
    svc.llm_config_service = _FakeLLMConfigService(_make_dummy_llm_config())  # type: ignore[assignment]

    t0 = time.perf_counter()
    resp = svc.search_sync(
        "acute pneumonia",
        entity_types=[SearchEntityType.CONCEPT],
        expand_with_llm=True,
        rerank_with_embeddings=True,
        limit=5,
    )
    elapsed = time.perf_counter() - t0

    assert resp.total_hits == 2
    # Wave 1 overlapped LLM (0.10s) with primary fulltext (0.06s) + primary embeddings (0.04s);
    # Wave 2 ran synthesized fulltext + query embed (0.06s) + delta doc embed (0.04s).
    # Sequential would be ~0.34s+; overlapped stays well under 0.27s.
    assert elapsed < 0.27

    doc_batches = [c for c, t in zip(fake_emb.calls, fake_emb.task_types) if t == "RETRIEVAL_DOCUMENT"]
    assert len(doc_batches) == 2
    # Wave 1 embedded cid-primary-1; Wave 2 embedded ONLY delta cid-delta-2 (no duplicate!)
    assert len(doc_batches[0]) == 1 and "233604007" in doc_batches[0][0]
    assert len(doc_batches[1]) == 1 and "385093006" in doc_batches[1][0]


def test_find_related_concepts_and_attach_related_execute_concurrently() -> None:
    """Verify find_related_concepts and _attach_related_to_hits fan out Neo4j queries concurrently."""

    class _DelayedRelatedClient(_FakeNeo4jClient):
        async def execute_query(
            self,
            query: str,
            parameters: Optional[Dict[str, Any]] = None,
            database: Optional[str] = None,
        ) -> List[Dict[str, Any]]:
            if "'forward' AS direction" in query or "'reverse' AS direction" in query or "shared_count" in query:
                await asyncio.sleep(0.05)
            return await super().execute_query(query, parameters, database)

    fake_client = _DelayedRelatedClient(
        {
            "'forward' AS direction": [
                {
                    "id": "rel-1",
                    "direction": "forward",
                    "rel_type": "IS_A",
                    "relationship_id": "Is a",
                    "vocabulary_id": "SNOMED",
                    "code": "111",
                    "display": "Parent",
                    "system_uri": "http://snomed.info/sct",
                }
            ],
            "'reverse' AS direction": [],
            "count(DISTINCT axis) AS shared_count": [],
        }
    )
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService())  # type: ignore[arg-type]
    from gosmart_dictionary_service.model.search import FHIRCoding, SearchHit

    hits = [
        SearchHit(
            id=f"seed-{i}",
            entity_type=SearchEntityType.CONCEPT,
            score=0.9,
            coding=FHIRCoding(system="http://snomed.info/sct", code=str(200 + i), display=f"Term {i}"),
            macro=f"http://snomed.info/sct|{200 + i}|Term {i}",
            properties={"vocabulary": "SNOMED"},
        )
        for i in range(3)
    ]

    t0 = time.perf_counter()
    asyncio.run(
        svc._attach_related_to_hits(
            hits,
            direction=RelationDirection.BOTH,
            include_shared_attributes=True,
            valid_only=True,
            related_limit=5,
            test_id=None,
        )
    )
    elapsed = time.perf_counter() - t0

    assert all(len(h.related) == 1 for h in hits)
    # 3 hits * 3 directional queries * 0.05s = 0.45s serially; concurrent fan-out completes near ~0.05-0.08s
    assert elapsed < 0.20


def test_search_find_ct_iod_and_patient_module_routes_and_prioritizes_name_matches() -> None:
    ciod_rows = [
        {
            "id": "ciod-rt-struct",
            "entity_type": "DicomCIOD",
            "code": "rt-structure-set",
            "ciod_id": "rt-structure-set",
            "name": "RT Structure Set",
            "description": "Radiotherapy Structure Set IOD referencing CT images and contours.",
            "system_uri": "http://gosmart.health/terminology/dicom-ciod",
            "lexical_score": 14.0,  # Higher raw BM25 from description alone
        },
        {
            "id": "ciod-ct-image",
            "entity_type": "DicomCIOD",
            "code": "ct-image",
            "ciod_id": "ct-image",
            "name": "CT Image",
            "description": "The Computed Tomography (CT) Image IOD specifies a CT image.",
            "system_uri": "http://gosmart.health/terminology/dicom-ciod",
            "lexical_score": 12.5,
        },
        {
            "id": "ciod-enhanced-ct",
            "entity_type": "DicomCIOD",
            "code": "enhanced-ct-image",
            "ciod_id": "enhanced-ct-image",
            "name": "Enhanced CT Image",
            "description": "The Enhanced Computed Tomography (CT) Image IOD.",
            "system_uri": "http://gosmart.health/terminology/dicom-ciod",
            "lexical_score": 11.8,
        },
    ]
    module_rows = [
        {
            "id": "mod-general-study",
            "entity_type": "DicomModule",
            "code": "general-study",
            "module_id": "general-study",
            "name": "General Study",
            "description": "This module specifies study attributes for a patient examination.",
            "system_uri": "http://gosmart.health/terminology/dicom-module",
            "lexical_score": 14.2,  # Higher raw BM25 from description alone
        },
        {
            "id": "mod-patient",
            "entity_type": "DicomModule",
            "code": "patient",
            "module_id": "patient",
            "name": "Patient",
            "description": "This module specifies attributes of the Patient.",
            "system_uri": "http://gosmart.health/terminology/dicom-module",
            "lexical_score": 12.0,
        },
        {
            "id": "mod-patient-demographic",
            "entity_type": "DicomModule",
            "code": "patient-demographic",
            "module_id": "patient-demographic",
            "name": "Patient Demographic",
            "description": "This module specifies patient demographic attributes.",
            "system_uri": "http://gosmart.health/terminology/dicom-module",
            "lexical_score": 11.5,
        },
        {
            "id": "mod-patient-study",
            "entity_type": "DicomModule",
            "code": "patient-study",
            "module_id": "patient-study",
            "name": "Patient Study",
            "description": "This module specifies attributes of the Patient at the time of the Study.",
            "system_uri": "http://gosmart.health/terminology/dicom-module",
            "lexical_score": 11.4,
        },
    ]

    class _StructDispatchClient(_FakeNeo4jClient):
        async def execute_query(
            self,
            query: str,
            parameters: Optional[Dict[str, Any]] = None,
            database: Optional[str] = None,
        ) -> List[Dict[str, Any]]:
            del database
            params = dict(parameters or {})
            self.calls.append((query, params))
            if "collect(DISTINCT cs.vocabulary_id) AS code_systems" in query:
                return [{"code_systems": ["LOINC", "SNOMED"], "has_dicom": True}]
            if "dicom_structure_fulltext_idx" in query:
                labels = set(params.get("labels") or [])
                out: List[Dict[str, Any]] = []
                if "DicomCIOD" in labels:
                    out.extend(ciod_rows)
                if "DicomModule" in labels:
                    out.extend(module_rows)
                return out
            return []

    fake_client = _StructDispatchClient({})
    nlu = ClinicalNLUService(client=fake_client, synthesize_fn=lambda *_: [])  # type: ignore[arg-type]
    svc = SearchService(client=fake_client, embedding_service=_FakeEmbeddingService(), nlu_service=nlu)  # type: ignore[arg-type]

    # 1) "FIND CT IOD" in Auto scope (entity_types=None) AND DICOM scope (entity_types=["dicom"])
    for scope_arg in (None, ["dicom"]):
        fake_client.calls.clear()
        resp = svc.search_sync(
            "FIND CT IOD",
            entity_types=scope_arg,
            rerank_with_embeddings=False,
            expand_with_llm=False,
            limit=10,
        )
        assert resp.warnings == []
        assert not any("concept_fulltext_idx" in q for q, _ in fake_client.calls)
        assert not any("dicom_element_fulltext_idx" in q for q, _ in fake_client.calls)
        struct_calls = [(q, p) for q, p in fake_client.calls if "dicom_structure_fulltext_idx" in q]
        assert len(struct_calls) == 1
        assert struct_calls[0][1]["labels"] == ["DicomCIOD"]
        assert struct_calls[0][1]["lucene_query"] == "name:(CT)^4 CT"
        assert [h.coding.display for h in resp.hits[:2]] == ["CT Image", "Enhanced CT Image"]
        assert all(h.entity_type == SearchEntityType.DICOM_CIOD for h in resp.hits)

    # 2) "FIND Patient Module" (case-insensitive) ranks Patient-named DicomModule nodes ahead of prose-only hits
    for query_text in ("FIND Patient Module", "find patient module"):
        fake_client.calls.clear()
        resp_mod = svc.search_sync(
            query_text,
            entity_types=None,
            rerank_with_embeddings=False,
            expand_with_llm=False,
            limit=10,
        )
        assert resp_mod.warnings == []
        struct_calls = [(q, p) for q, p in fake_client.calls if "dicom_structure_fulltext_idx" in q]
        assert len(struct_calls) == 1
        assert struct_calls[0][1]["labels"] == ["DicomModule"]
        top_names = [h.coding.display for h in resp_mod.hits[:3]]
        assert top_names[0] == "Patient"
        assert set(top_names) == {"Patient", "Patient Demographic", "Patient Study"}
        assert resp_mod.hits[-1].coding.display == "General Study"
        assert all(h.entity_type == SearchEntityType.DICOM_MODULE for h in resp_mod.hits)

    # 3) "FIND CT IOD (or Modules)" searches both DicomCIOD and DicomModule with clean subject "CT"
    fake_client.calls.clear()
    resp_both = svc.search_sync(
        "FIND CT IOD (or Modules)",
        entity_types=None,
        rerank_with_embeddings=False,
        expand_with_llm=False,
        limit=10,
    )
    struct_calls = [(q, p) for q, p in fake_client.calls if "dicom_structure_fulltext_idx" in q]
    assert len(struct_calls) == 1
    assert struct_calls[0][1]["labels"] == ["DicomCIOD", "DicomModule"]
    assert struct_calls[0][1]["lucene_query"] == "name:(CT)^4 CT"
    assert resp_both.total_hits > 0

    # 4) Untyped Auto query (e.g. "image-plane") now includes DICOM structural index as well
    fake_client.calls.clear()
    svc.search_sync(
        "image-plane",
        entity_types=None,
        rerank_with_embeddings=False,
        expand_with_llm=False,
        limit=10,
    )
    assert any("dicom_structure_fulltext_idx" in q for q, _ in fake_client.calls)
    assert any("dicom_element_fulltext_idx" in q for q, _ in fake_client.calls)
    assert any("concept_fulltext_idx" in q for q, _ in fake_client.calls)
