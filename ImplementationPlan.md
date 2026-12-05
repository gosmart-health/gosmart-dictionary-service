# Implementation Plan: Optimize Search Response Time via Concurrent Execution & Pykka Search Actors

## Problem & Analysis

Users experience high query latency during dictionary search. Tracing [`SearchService.search`](./src/gosmart_dictionary_service/service/search_service.py#L1011-L1197), [`ClinicalNLUService.parse_async`](./src/gosmart_dictionary_service/service/nlu_service.py#L722-L899), and [`EmbeddingService.compute_vectors`](./src/gosmart_dictionary_service/service/embedding_service.py#L187-L226) shows that latency is dominated by **strictly serialized I/O stages** and **redundant per-phrase work**:

1. **LLM Query Expansion Blocks Primary Retrieval & Embedding ([`nlu_service.py`](./src/gosmart_dictionary_service/service/nlu_service.py#L866-L881))**:
   - After local spaCy/regex entity extraction and reverse-lookup, the primary/rewritten query, extracted codes, inferred vocabularies/domains, and target entity types are **100% known**.
   - However, `SearchService.search` awaits `ClinicalNLUService.parse_async` to completion—blocking on `ai.generate(...)` for LLM phrase synthesis (400–2,000+ ms)—before starting deterministic exact lookups, primary full-text search, or primary query/candidate embeddings.
2. **Sequential Multi-Phrase & Multi-Domain Discovery ([`_execute_multi_phrase_discovery`](./src/gosmart_dictionary_service/service/search_service.py#L1831-L1959))**:
   - Iterates sequentially over `weighted_phrases` (`1` primary + up to `3` LLM phrases = `4` phrases) and sequentially awaits [`_search_clinical`](./src/gosmart_dictionary_service/service/search_service.py#L2170-L2304) then [`_search_dicom`](./src/gosmart_dictionary_service/service/search_service.py#L2306-L2426).
   - Inside `_search_dicom`, `_DICOM_ELEMENT_FULLTEXT_CYPHER` and `_DICOM_STRUCTURE_FULLTEXT_CYPHER` also run sequentially.
   - Each `(phrase, domain)` independently calls `_rerank_candidates_in_memory`, producing up to **9 serialized embedding HTTP round-trips** (`1` query batch + `4` Clinical batches + `4` DICOM batches) instead of running lexical/graph queries concurrently and deduplicating candidates before embedding.
3. **Sequential Graph Traversals ([`find_related_concepts`](./src/gosmart_dictionary_service/service/search_service.py#L1329-L1405), [`_attach_related_to_hits`](./src/gosmart_dictionary_service/service/search_service.py#L2495-L2526), [`_handle_code_intent`](./src/gosmart_dictionary_service/service/search_service.py#L1961-L2079))**:
   - `find_related_concepts` awaits `_RELATED_FORWARD_CYPHER`, `_RELATED_REVERSE_CYPHER`, and `_RELATED_SHARED_ATTRS_CYPHER` sequentially (3 serial Neo4j round-trips).
   - `_attach_related_to_hits` loops sequentially over up to 20 hits (up to 60 serial Neo4j round-trips when `include_related=True`).
   - Multiple extracted codes in `_reverse_lookup_entity`, `SearchService.search`, and `_handle_code_intent` are also resolved sequentially.
4. **Uncached `LLM_Config` Lookups ([`llm_config_service.py`](./src/gosmart_dictionary_service/service/llm_config_service.py#L336-L384))**:
   - Every `_safe_embed_texts` call and `_resolve_inference_config` call queries Neo4j for `embedding-v1` / `inference-v1` (up to **10 redundant Neo4j config queries** per search).
5. **Pure-Python Vector Loop & Ephemeral Single-Request Cache**:
   - [`cosine_similarity`](./src/gosmart_dictionary_service/service/search_service.py#L722-L736) and [`normalize_and_truncate_vector`](./src/gosmart_dictionary_service/model/embedding.py#L20-L53) use element-by-element Python loops rather than Python 3.14's C-accelerated `math.sumprod`.
   - `candidate_vec_cache` only lasts for a single `search()` call, forcing re-embedding of common dictionary terms on repeat or overlapping queries.

---

## Confirmed Design Decisions

1. **Full 3-Actor Pykka Pools (`GraphQueryActor`, `EmbeddingActor`, `LLMExpansionActor`)**:
   - A single `pykka.ThreadingActor` processes its mailbox serially; therefore, each search capability uses a bounded **`ActorPool`** (`GraphQueryActor` × 8, `EmbeddingActor` × 4, `LLMExpansionActor` × 4) for true parallel execution off the FastAPI/MCP event loop.
   - `GraphQueryActor` executes read-only Cypher queries synchronously via [`Neo4jClient.get_sync_driver()`](./src/gosmart_dictionary_service/db/neo4j.py#L95-L117) (`session.execute_read`).
   - `EmbeddingActor` and `LLMExpansionActor` each maintain **one persistent thread-local `asyncio.AbstractEventLoop` created in `on_start()` and closed in `on_stop()`**, preserving `genkit_google_genai`'s `@loop_local_client` HTTP keep-alive connections across requests.
   - `ActorPool.ask_async()` bridges `pykka.ThreadingFuture` non-blockingly (`asyncio.to_thread` / `loop.call_soon_threadsafe`) so FastAPI/MCP event loops are never blocked.
   - When unit tests inject async mocks (`_FakeNeo4jClient`, `_FakeEmbeddingService`, `_synthesize_fn`) or `SEARCH_ACTORS_ENABLED=False`, `SearchService` transparently runs the same two-wave concurrent `asyncio.gather` pipeline directly on the caller's loop.
2. **Ephemeral In-Memory Vector Cache + `LLM_Config` TTL Cache**:
   - Add a thread-safe bounded LRU + TTL vector cache (`max_size=4096`, `ttl_sec=300.0`) inside `EmbeddingActor` / `EmbeddingService` keyed by `(config_fingerprint, task_type, text)` so repeated queries and overlapping candidate concepts skip provider HTTP calls while preserving instant model switching.
   - Add a thread-safe 60s TTL cache on `LLMConfigService.get_llm_config_by_tag` / `get_llm_config_by_tag_sync`, invalidated on `upsert_llm_config*` and `delete_llm_config`.

---

## Proposed Changes

### 1. Configuration & Lifespan ([`config.py`](./src/gosmart_dictionary_service/core/config.py), [`main.py`](./src/gosmart_dictionary_service/main.py))

- Add `Settings` fields (`GOSMART_DS_*`):
  - `SEARCH_ACTORS_ENABLED: bool = True`
  - `GRAPH_QUERY_ACTOR_POOL_SIZE: int = 8`
  - `EMBEDDING_ACTOR_POOL_SIZE: int = 4`
  - `LLM_EXPANSION_ACTOR_POOL_SIZE: int = 4`
  - `LLM_CONFIG_CACHE_TTL_SEC: float = 60.0`
  - `EMBEDDING_CACHE_MAX_SIZE: int = 4096`
  - `EMBEDDING_CACHE_TTL_SEC: float = 300.0`
- Start and gracefully stop `search_actor_runtime` inside FastAPI [`lifespan`](./src/gosmart_dictionary_service/main.py#L55-L118), with lazy thread-safe startup for CLI / standalone callers.

### 2. Pykka Search Actor Pools & Messages ([`actor_message.py`](./src/gosmart_dictionary_service/model/actor_message.py), [`actor/`](./src/gosmart_dictionary_service/actor/__init__.py))

- Add Pydantic message models in [`actor_message.py`](./src/gosmart_dictionary_service/model/actor_message.py):
  - `GraphQueryMessage` (`cypher`, `parameters`, `database`, `test_id`)
  - `EmbedTextsMessage` (`texts`, `config`, `task_type`, `titles`, `use_cache`)
  - `ExpandQueryPhrasesMessage` (`seed_query`, `raw_query`, `normalized_query`, `context_notes`, `config`, `max_phrases`)
- Implement actor pool & workers:
  - `src/gosmart_dictionary_service/actor/pool.py`: Generic `ActorPool[T]` (`ask_async`, `ask_sync`, `stop_all`) and `SearchActorRuntime`.
  - `src/gosmart_dictionary_service/actor/graph_query_actor.py`: `GraphQueryActor(pykka.ThreadingActor)` backed by `Neo4jClient.get_sync_driver()`.
  - `src/gosmart_dictionary_service/actor/embedding_actor.py`: `EmbeddingActor(pykka.ThreadingActor)` with persistent thread-local loop + shared thread-safe `EmbeddingCache` (LRU + TTL).
  - `src/gosmart_dictionary_service/actor/llm_expansion_actor.py`: `LLMExpansionActor(pykka.ThreadingActor)` with persistent thread-local loop executing Genkit `ai.generate(...)`.
  - Export new actors and runtime in [`actor/__init__.py`](./src/gosmart_dictionary_service/actor/__init__.py).

### 3. Config Caching & Fast Vector Math ([`llm_config_service.py`](./src/gosmart_dictionary_service/service/llm_config_service.py), [`embedding.py`](./src/gosmart_dictionary_service/model/embedding.py), [`search_service.py`](./src/gosmart_dictionary_service/service/search_service.py))

- Add thread-safe TTL cache in `LLMConfigService.get_llm_config_by_tag` and `get_llm_config_by_tag_sync`, invalidated on `upsert_llm_config*` and `delete_llm_config`.
- Replace Python element-wise loops in [`cosine_similarity`](./src/gosmart_dictionary_service/service/search_service.py#L722-L736) and [`normalize_and_truncate_vector`](./src/gosmart_dictionary_service/model/embedding.py#L20-L53) with C-accelerated `math.sumprod`.

### 4. Two-Wave Concurrent NLU & Search Pipeline ([`nlu_service.py`](./src/gosmart_dictionary_service/service/nlu_service.py), [`search_service.py`](./src/gosmart_dictionary_service/service/search_service.py))

- **NLU Split (`ClinicalNLUService`)**:
  - Add `prepare_parse_async()` (local spaCy/regex + cached schema check + concurrent `_reverse_lookup_entity` via `GraphQueryActor` / `asyncio.gather`) and `expand_phrases_async()` (via `LLMExpansionActor` / async).
  - Keep `parse_async()` and `parse()` backward-compatible.
- **Wave 1 (immediately after `prepare_parse_async`, concurrent with LLM expansion)**:
  - Run `expand_phrases_async` (`LLMExpansionActor` pool) **in parallel** with:
    - Deterministic exact code lookups (`lookup_code` / `lookup_dicom` concurrently across `extracted_codes`),
    - Primary query embedding (`EmbeddingActor` pool, `RETRIEVAL_QUERY`),
    - Primary Clinical full-text + parent convergence + attr hydration (`GraphQueryActor` pool) and DICOM Element + DICOM Structure full-text (`GraphQueryActor` pool),
    - Primary candidate document embedding (`EmbeddingActor` pool, `RETRIEVAL_DOCUMENT`, cache-checked) as soon as primary candidates arrive while the LLM is still generating.
- **Wave 2 (once `synthesized_phrases` arrive)**:
  - Run all synthesized phrases' Clinical full-text (+ parent convergence) and DICOM Element/Structure full-text queries **concurrently** alongside one batched embedding call for `synthesized_phrases` (`RETRIEVAL_QUERY`).
  - Deduplicate newly discovered candidates across all phrases, hydrate Clinical attributes once for new IDs only, and embed newly discovered Clinical + DICOM candidate documents in **one cache-aware batch**.
- **Concurrent Graph Traversals**:
  - Parallelize [`find_related_concepts`](./src/gosmart_dictionary_service/service/search_service.py#L1329-L1405) (forward + reverse + shared-attributes concurrently), [`_attach_related_to_hits`](./src/gosmart_dictionary_service/service/search_service.py#L2495-L2526) (bounded concurrency across hits), [`_search_dicom`](./src/gosmart_dictionary_service/service/search_service.py#L2306-L2426) (element + structure queries concurrently), and [`_handle_code_intent`](./src/gosmart_dictionary_service/service/search_service.py#L1961-L2079) (concurrent across extracted codes).

### 5. Documentation Check (`AGENTS.md` §1)

- Document the new `GOSMART_DS_*` search actor and cache settings in [`README.md`](./README.md) and [`docs/zensical/docs/`](./docs/zensical/docs).

---

## Verification Plan

1. **Ruff Lint & Format Gate (`AGENTS.md` §2)**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   ```
2. **Unit Tests (`AGENTS.md` §3–4)**:
   - Add modular unit tests covering `ActorPool`, `GraphQueryActor`, `EmbeddingActor` (LRU/TTL cache & model-fingerprint isolation), `LLMExpansionActor`, `LLMConfigService` TTL cache invalidation, and concurrent overlap/deduplication in `SearchService` & `ClinicalNLUService`.
   ```bash
   uv run pytest tests/unit/
   ```
3. **Live Integration & Latency Smoke Check**:
   ```bash
   uv run pytest tests/integration/test_search_service_neo4j.py
   ```
4. **IDE Code Analysis**:
   - Run PyCharm `lint_files` (`min_severity=strong_warning`) on all modified source files.
