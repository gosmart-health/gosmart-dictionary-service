# Implementation Plan: Discontinue Persisted Embedding Indexes & Consolidate DICOM Hybrid Lucene + Runtime Rerank Search

## Goal

Discontinue persisted Neo4j vector embeddings (`(:Embedding)-[:EMBEDS]->(n)` and `embedding_vector_idx`) across schema, ingestion pipelines, actors, and CLI tooling, and migrate DICOM search to the same unified **retrieve-and-rerank** architecture used for clinical `:Concept` search (LLM Query Expansion via `ClinicalNLUService` → Neo4j Lucene BM25 lexical retrieval → local in-memory runtime vector embedding cosine reranking via `EmbeddingService.compute_vectors`).

Reference design note: [`docs/articles/why_abondoned_embedding.md`](./docs/articles/why_abondoned_embedding.md)

---

## Confirmed Design Decisions

1. **Full Removal of Persisted `:Embedding` Infrastructure:**
   - Remove `embedding_schema.cypher`, `:Embedding` / `:EMBEDS` graph models, `EmbeddingActor`, Neo4j `:Embedding` persistence methods on `EmbeddingService`, and all `--compute-embeddings` / embedding-persistence options across both `ingest-dicom` and `ingest-clinical-terms`.
   - Retain **runtime in-memory vector computation** (`EmbeddingService.compute_vectors`, `EmbeddingService.compute_vectors_sync`, Genkit provider caching for `ollama` / `googleai` / `vertexai`, and `normalize_and_truncate_vector`) exclusively for query-time candidate reranking.
2. **Expanded DICOM Lucene Full-Text Coverage (`dicom_structure_fulltext_idx`):**
   - Expand `dicom_structure_fulltext_idx` in [`dicom_schema.cypher`](./src/gosmart_dictionary_service/db/dicom_schema.cypher) to include `:DicomConfidentialityProfile` (which previously matched only via `embedding_vector_idx`) as well as key structural identifier/context fields (`ciod_id`, `module_id`, `macro_id`, `sop_class_uid`, `ciod_name`, `modality`, `tag`, `attribute_id`, `basic_profile`) alongside `name` and `description`.
   - Keep `dicom_element_fulltext_idx` on `:DicomElement` (`[n.name, n.keyword, n.tag, n.tag_hex, n.description]`).
3. **Clinical Search Scope:**
   - Keep clinical search scoped to `:Concept` (`concept_fulltext_idx` on `[n.display, n.code, n.synonyms]`), with `:CodeSystem` metadata joined onto `:Concept` hits as today.
4. **Consolidated Hybrid Search Pipeline (`SearchService`):**
   - Extract a shared in-memory candidate reranking helper (`_rerank_candidates_in_memory`) used by both `_search_clinical` and `_search_dicom`.
   - Share `precomputed_query_vec` (`phrase_vec_map` in multi-phrase NLU expansion and single-query vector in single-phrase mode) and `candidate_vec_cache` across both clinical and DICOM search legs so query phrases and repeated candidate hits are embedded at most once per request.
   - Remove `_DICOM_VECTOR_SEARCH_CYPHER` and `MatchSource.VECTOR`.
5. **Existing Neo4j Database Migration Policy:**
   - Update `.cypher` schema scripts only (no destructive auto-drop in `schema_loader.py`); document manual Cypher statements for dropping `embedding_vector_idx` and recreating `dicom_structure_fulltext_idx` on existing Neo4j instances.

---

## Proposed Code Changes

### 1. Neo4j Schema & Loader ([`src/gosmart_dictionary_service/db/`](./src/gosmart_dictionary_service/db/))

- **Delete [`src/gosmart_dictionary_service/db/embedding_schema.cypher`](./src/gosmart_dictionary_service/db/embedding_schema.cypher).**
- **Update [`src/gosmart_dictionary_service/db/schema_loader.py`](./src/gosmart_dictionary_service/db/schema_loader.py):**
  - Remove `"embedding_schema.cypher"` from `SCHEMA_SCRIPT_FILES`, leaving:
    ```python
    SCHEMA_SCRIPT_FILES: Tuple[str, ...] = (
        "system_schema.cypher",
        "dicom_schema.cypher",
        "clinical_schema.cypher",
    )
    ```
  - Update module/function docstrings accordingly.
- **Update [`src/gosmart_dictionary_service/db/dicom_schema.cypher`](./src/gosmart_dictionary_service/db/dicom_schema.cypher):**
  - Expand `dicom_structure_fulltext_idx` so all structural and confidentiality DICOM entity types are searchable via Lucene:
    ```cypher
    CREATE FULLTEXT INDEX dicom_structure_fulltext_idx IF NOT EXISTS
    FOR (n:DicomCIOD|DicomModule|DicomMacro|DicomSOPClass|DicomConfidentialityProfile)
    ON EACH [
      n.name,
      n.description,
      n.ciod_id,
      n.module_id,
      n.macro_id,
      n.sop_class_uid,
      n.ciod_name,
      n.modality,
      n.tag,
      n.attribute_id,
      n.basic_profile
    ];
    ```

### 2. Unified Hybrid Lucene + Runtime Rerank Search ([`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py), [`src/gosmart_dictionary_service/model/search.py`](./src/gosmart_dictionary_service/model/search.py), [`src/gosmart_dictionary_service/service/chat_service.py`](./src/gosmart_dictionary_service/service/chat_service.py))

- **Remove Persisted Vector Index Querying:**
  - Delete `_DICOM_VECTOR_SEARCH_CYPHER` (`CALL db.index.vector.queryNodes('embedding_vector_idx', ...)`).
  - Remove `MatchSource.VECTOR` from `MatchSource` in [`model/search.py`](./src/gosmart_dictionary_service/model/search.py) and `_primary_source_label` in [`service/chat_service.py`](./src/gosmart_dictionary_service/service/chat_service.py).
- **Complete DICOM Full-Text Projection:**
  - Update `_DICOM_STRUCTURE_FULLTEXT_CYPHER` `RETURN` fields to include `n.tag AS tag`, `n.attribute_id AS attribute_id`, `n.basic_profile AS basic_profile`, `properties(n)['modality'] AS modality`, and `n.link_to_standard AS link_to_standard` so `DicomConfidentialityProfile` and `DicomSOPClass` rows hydrate with full metadata directly from Lucene hits.
- **Contextual DICOM Runtime Embedding Text Builder (`_build_dicom_candidate_embedding_text`):**
  - Construct deterministic, domain-contextualized strings for runtime candidate vectorization across all DICOM labels:
    - `DicomElement`: `"DICOM Element {tag} {keyword} [{vr}]: {name} | {description[:360]}"`
    - `DicomSOPClass`: `"DICOM SOP Class {sop_class_uid} ({ciod_name}, Modality {modality}): {name}"`
    - `DicomCIOD`: `"DICOM CIOD ({ciod_id}, Modality {modality}): {name} | {description[:360]}"`
    - `DicomModule`: `"DICOM Module ({module_id}): {name} | {description[:360]}"`
    - `DicomMacro`: `"DICOM Macro ({macro_id}): {name} | {description[:360]}"`
    - `DicomConfidentialityProfile`: `"DICOM PS3.15 Confidentiality Profile {tag} [{attribute_id}] (Basic Profile {basic_profile}): {name}"`
- **Shared In-Memory Reranking Engine (`_rerank_candidates_in_memory`):**
  - Consolidate runtime vectorization + cosine similarity scoring into a single helper used by both `_search_clinical` and `_search_dicom`:
    1. Uses `precomputed_query_vec` when provided, otherwise embeds `[query_text]` via `_safe_embed_texts`.
    2. Reuses `candidate_vec_cache` (`Dict[str, List[float]]`) across multi-phrase expansion calls; batch-embeds only uncached candidate texts in a single `_safe_embed_texts` call.
    3. Computes `max(0.0, cosine_similarity(query_vec, cvec))` for every candidate in memory.
- **Refactor `_search_dicom` to Match `_search_clinical`:**
  - Accept `precomputed_query_vec: Optional[List[float]] = None` and `candidate_vec_cache: Optional[Dict[str, List[float]]] = None`.
  - Retrieve candidate pool from `dicom_element_fulltext_idx` and `dicom_structure_fulltext_idx` (pool size `max(limit * 4, 24)` when semantic reranking is enabled, `max(limit * 2, 10)` otherwise) with entity-type and modality filtering.
  - Rerank candidates in memory via `_rerank_candidates_in_memory`:
    - When runtime embeddings succeed (`has_vec_rerank`): `blended = 0.65 * vec_score + 0.35 * norm_lex` (+ `0.05` exact keyword/tag token alignment bonus, capped at `0.99`), marking `[MatchSource.FULLTEXT, MatchSource.HYBRID]` when `vec_score > 0.0` (else `[MatchSource.FULLTEXT]`).
    - When `use_semantic=False` or the embedding provider is offline: graceful lexical-only fallback (`0.85 * norm_lex`, `[MatchSource.FULLTEXT]`).
- **Share Phrase Vectors & Candidate Cache Across Multi-Phrase & Single-Phrase Discovery:**
  - Update `_execute_multi_phrase_discovery` and single-phrase `search()` so `phrase_vec_map` / `precomputed_query_vec` and `candidate_vec_cache` are passed to **both** `_search_clinical` and `_search_dicom` (including `SearchDomain.ALL` cross-domain searches).

### 3. Discontinue Persisted `:Embedding` Models, Actors, Services & Ingestion Flags

- **Models:**
  - [`src/gosmart_dictionary_service/model/embedding.py`](./src/gosmart_dictionary_service/model/embedding.py): Remove persisted graph models (`DictionaryEmbeddingFieldTag`, `Embedding`, `EmbedsRelation`), keeping `DEFAULT_EMBEDDING_DIMENSION` and `normalize_and_truncate_vector`.
  - [`src/gosmart_dictionary_service/model/actor_message.py`](./src/gosmart_dictionary_service/model/actor_message.py): Remove `ALLOWED_EMBEDDING_TARGET_LABELS`, `EmbeddingItem`, `EmbeddingBatchMessage`, and all `compute_embeddings` / `embedding_*` / `embed_*` / `contextual_embedding_text` fields on `DicomIngestMessage` and `ClinicalTermsIngestMessage`.
- **Embedding Service (`Runtime Compute Only`):**
  - [`src/gosmart_dictionary_service/service/embedding_service.py`](./src/gosmart_dictionary_service/service/embedding_service.py): Remove `EmbeddingBatchReport`, `_build_upsert_embeddings_cypher`, `find_existing_embedding_texts_sync`, `persist_embeddings_sync`, and `embed_items_sync`. Retain Genkit client lifecycle, `compute_vectors_sync`, and `compute_vectors`.
- **Actors:**
  - Delete [`src/gosmart_dictionary_service/actor/embedding_actor.py`](./src/gosmart_dictionary_service/actor/embedding_actor.py) and remove `EmbeddingActor` from [`src/gosmart_dictionary_service/actor/__init__.py`](./src/gosmart_dictionary_service/actor/__init__.py).
  - Simplify [`src/gosmart_dictionary_service/actor/dicom_ingestion_actor.py`](./src/gosmart_dictionary_service/actor/dicom_ingestion_actor.py) and [`src/gosmart_dictionary_service/actor/clinical_terms_ingestion_actor.py`](./src/gosmart_dictionary_service/actor/clinical_terms_ingestion_actor.py) (retaining the Pykka Actor Model for multi-threaded/blocking Neo4j ingestion and `test_id` cleanup, removing `embedding_actor_ref` dispatch).
- **Ingestors & CLI:**
  - [`src/gosmart_dictionary_service/ingestor/dicom_ingestor.py`](./src/gosmart_dictionary_service/ingestor/dicom_ingestor.py): Remove `build_dicom_embedding_items`, `embedding_service` coupling, and embedding fields on `DicomIngestionOptions`, `DicomGraphPayload`, and `DicomIngestionReport`.
  - [`src/gosmart_dictionary_service/ingestor/clinical_terms_ingestor.py`](./src/gosmart_dictionary_service/ingestor/clinical_terms_ingestor.py): Remove `build_concept_embedding_items`, `embedding_service` / `embedding_dispatch_fn` coupling, and embedding fields on `ClinicalIngestionOptions` and `ClinicalIngestionReport`.
  - [`src/gosmart_dictionary_service/__main__.py`](./src/gosmart_dictionary_service/__main__.py): Remove `--compute-embeddings`, `--embedding-tag`, `--embedding-batch-size`, `--no-skip-existing-embeddings`, `--raw-embedding-text`, `--embed-all-concepts`, and `--embed-synonyms` CLI options and `EmbeddingActor` wiring from `ingest-dicom` and `ingest-clinical-terms`.

---

## Manual Neo4j Index Migration (For Existing Databases)

Because `.cypher` schema scripts remain non-destructive (`IF NOT EXISTS`), run the following Cypher statements once against existing Neo4j instances before running `gosmart-dictionary-service init-schema`:

```cypher
// 1. Drop discontinued persisted :Embedding vector index & constraints
DROP INDEX embedding_vector_idx IF EXISTS;
DROP CONSTRAINT embedding_id_unique IF EXISTS;
DROP INDEX embedding_model_tag_idx IF EXISTS;
DROP INDEX embedding_test_id_idx IF EXISTS;

// 2. Drop dicom_structure_fulltext_idx so init-schema recreates it with DicomConfidentialityProfile & expanded fields
DROP INDEX dicom_structure_fulltext_idx IF EXISTS;

// 3. (Optional) Remove legacy persisted :Embedding nodes in batches to reclaim disk/RAM
// MATCH (e:Embedding) CALL { WITH e DETACH DELETE e } IN TRANSACTIONS OF 5000 ROWS;
```

---

## Testing & Documentation Plan

1. **Unit Tests:**
   - [`tests/unit/test_search_service.py`](./tests/unit/test_search_service.py):
     - Replace `_DICOM_VECTOR_SEARCH_CYPHER` / `embedding_vector_idx` mocks with tests verifying DICOM hybrid Lucene + local in-memory runtime vector reranking (`MatchSource.FULLTEXT` + `MatchSource.HYBRID`), `_build_dicom_candidate_embedding_text` across all DICOM labels (including `DicomConfidentialityProfile`), shared `phrase_vec_map` & `candidate_vec_cache` across multi-phrase LLM query expansion, and graceful lexical fallback when embeddings are disabled or offline.
   - [`tests/unit/test_embedding_service.py`](./tests/unit/test_embedding_service.py):
     - Focus unit tests on `normalize_and_truncate_vector`, Genkit provider client caching (`ollama`, `googleai`, `vertexai`), `compute_vectors_sync`, and async `compute_vectors` (removing `EmbeddingActor` and Neo4j `:Embedding` persistence tests).
   - [`tests/unit/test_dicom_ingestor.py`](./tests/unit/test_dicom_ingestor.py) & [`tests/unit/test_clinical_terms_ingestor.py`](./tests/unit/test_clinical_terms_ingestor.py):
     - Update ingestion service, Pykka ingestion actor, and CLI tests to reflect removal of `EmbeddingActor` and `--compute-embeddings`.
   - [`tests/unit/test_clinical_models.py`](./tests/unit/test_clinical_models.py), [`tests/unit/test_system_group_llm_config.py`](./tests/unit/test_system_group_llm_config.py), & [`tests/unit/test_chat_service.py`](./tests/unit/test_chat_service.py):
     - Update schema loader assertions (`SCHEMA_SCRIPT_FILES` without `embedding_schema.cypher`, expanded `dicom_structure_fulltext_idx` with `DicomConfidentialityProfile`), remove `Embedding` / `EmbedsRelation` model tests, and update `MatchSource` assertions in `test_chat_service.py`.
2. **Neo4j Integration Tests (Pre-Test `test_id` Cleanup Only per `AGENTS.md` §3–4):**
   - [`tests/integration/test_dicom_pipeline_neo4j.py`](./tests/integration/test_dicom_pipeline_neo4j.py) & [`tests/integration/test_clinical_terms_pipeline_neo4j.py`](./tests/integration/test_clinical_terms_pipeline_neo4j.py):
     - Verify Pykka `DicomIngestionActor` and `ClinicalTermsIngestionActor` end-to-end against live Neo4j without `:Embedding` node persistence, preserving post-test `test_id` data for inspection.
   - [`tests/integration/test_search_service_neo4j.py`](./tests/integration/test_search_service_neo4j.py):
     - Verify DICOM Lucene retrieval + runtime in-memory vector reranking + LLM query expansion across `DicomElement`, structural nodes (`DicomCIOD` / `DicomModule` / `DicomSOPClass`), and `DicomConfidentialityProfile`.
3. **Documentation Updates (`AGENTS.md` §1):**
   - Update [`README.md`](./README.md), [`docs/design_notes/architecture.md`](./docs/design_notes/architecture.md), [`docs/zensical/docs/architecture.md`](./docs/zensical/docs/architecture.md), [`docs/zensical/docs/getting-started/index.md`](./docs/zensical/docs/getting-started/index.md), and [`.env.example`](./.env.example) to reflect the unified Lucene + runtime in-memory vector rerank architecture, removal of persisted `:Embedding` / `embedding_vector_idx` and `--compute-embeddings` CLI flags, and manual Neo4j index migration steps.

---

## Verification Gate (Post-Approval)

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/unit -v
uv run pytest tests/integration/test_dicom_pipeline_neo4j.py tests/integration/test_clinical_terms_pipeline_neo4j.py tests/integration/test_search_service_neo4j.py -v
uv run --group docs zensical build --strict --clean
```
