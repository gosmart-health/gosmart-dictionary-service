# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.0] - 2026-12-16

### Added
- **Interactive Ontology & Dictionary Graph Explorer (`/explore?mode=graph`)**:
  - Added an interactive, Neo4j Browser-style desktop graph exploration mode powered by vendored **Cytoscape.js 3.30.4** and **Mithril.js 2.2.12** (`web/static/vendor/`, zero npm/build pipeline, works offline) with a split-pane canvas and right-hand Inspector panel (`web/static/explore_graph.js`, `web/static/style.css`).
  - Added **Explore Graph** buttons on both `/explore` Search Result rows and the Entity Detail header, toggling cleanly between `Table View` and `Graph Explorer` (`mode=graph`).
  - Implemented focused single-node-at-a-time traversal: configurable **Expand width** defaulting to `1 (single)`, searchable **Connected Neighbors** list in the Inspector with per-neighbor `+ Add` / `Focus` controls, single-click node/edge inspection, double-click expansion, and a **Collapse chain on re-click** checkbox mode (plus Inspector **Collapse Chain** button) that recursively hides descendant branches when backtracking.
  - Added relationship category filter pills (`Hierarchy`, `Crosswalks`, `Attributes`, `DICOM`), layout switcher (`Force (CoSE)`, `Concentric`, `Hierarchy`), zoom/fit/reset controls, and live Light/Dark theme synchronization.
- **Unmetered Graph Neighborhood REST API**:
  - Added `GET /api/v1/explore/neighborhood` (`api/v1/endpoints/explore.py`) returning 1-hop/2-hop `EntityNeighborhood` JSON by `id` or `code`/`vocab`/`entity_type` (authenticated via session cookie, Bearer JWT, or `X-API-Key`; unmetered).
  - Enriched `GraphNodeView` with canonical FHIR CodeSystem URI (`system`) and `GraphEdgeView` with deterministic edge `id` for idempotent multi-hop graph merging.
  - Added isolated unit test suite (`tests/unit/test_explore_graph.py`).
- **DICOM Structured Conditions, Value Domains & Dictionary Versioning (#25)**:
  - Added machine-readable `structured_condition` ASTs for tag-anchored `C` rules, value domain projections, and deterministic DICOM dictionary versioning (`DicomDictionaryService`, `spec_parser.py`).
- **Docker Build & Multi-Arch Release Workflow (#23)**:
  - Added Dockerfile and multi-architecture container release workflow.

## [0.3.0] - 2026-12-11

### Added
- **DICOM Standard Knowledge API (#17, #19)**:
  - Added versioned DICOM dictionary endpoints under `/api/v1/dicom` (`GET /api/v1/dicom/health`, `GET /api/v1/dicom/ciods/{sop_class_uid}`, `GET /api/v1/dicom/containers/{container_id}/elements`, `GET /api/v1/dicom/elements/{tag}`, `GET /api/v1/dicom/context-groups/{cid}`) backed by `DicomDictionaryService` and shared `models.dictionary` contracts from `gosmart-models`.
  - Projected PS3.3 defining module references (`defining_modules`) from `USES_ELEMENT` relationships into `/api/v1/dicom/elements/{tag}` responses with deterministic deduplication and sorting (#19).
  - Added `DicomContextGroup` Neo4j schema constraints/indexes (`dicom_schema.cypher`), `Neo4jClient.read_transaction`, `STATUS_NOT_FOUND`, and REST client live verification files (`tests/rest-client-live/`).
  - Added comprehensive unit test coverage (`tests/unit/test_dicom_api.py`, `tests/unit/test_dicom_dictionary_service.py`, bringing isolated unit tests to 227) and Neo4j integration test coverage (`tests/integration/test_dicom_pipeline_neo4j.py`).

### Changed
- **Neo4j Local Docker & Auth Configuration**:
  - Required Neo4j password authentication across `neo4j-local-docker/docker-compose-small.yaml`, `docker-compose-16G.yaml`, and `docker-compose-32G.yaml` (renamed from `docker-compose.yaml`) with `neo4j-local-docker/.gitignore`.
  - Re-tuned heap and pagecache sizes in `neo4j-local-docker/docker-compose-16G.yaml` for dedicated 16 GB RAM hosts.
- **Packaging**:
  - Configured `gosmart-models` in `pyproject.toml` (`[tool.uv.sources]`) to resolve from the public `gosmart-health/gosmart-models` GitHub repository (`subdirectory = "python"`).

### Fixed
- Isolated `test_dicom_endpoints_allow_optional_authentication` in `tests/unit/test_dicom_api.py` from live Neo4j quota-refill queries so the unit test suite runs cleanly in offline CI environments.

## [0.2.0] - 2026-12-05

### Added
- **Concurrent Search Architecture & Pykka Search Actor Pools (#15)**:
  - Bounded Pykka `ThreadingActor` worker pools (`GraphQueryActor`, `EmbeddingActor`, `LLMExpansionActor`) managed by `SearchActorRuntime` (`actor/pool.py`) with a non-blocking `asyncio` bridge (`ActorPool.ask_async`) and FastAPI lifespan startup/shutdown integration.
  - Ephemeral thread-safe bounded LRU + TTL `EmbeddingCache` (`GOSMART_DS_EMBEDDING_CACHE_MAX_SIZE`, `GOSMART_DS_EMBEDDING_CACHE_TTL_SEC`) keyed by full provider/model/task/text fingerprint, plus 60s TTL caching with write invalidation in `LLMConfigService` (`GOSMART_DS_LLM_CONFIG_CACHE_TTL_SEC`).
  - Configuration controls for search concurrency (`GOSMART_DS_SEARCH_ACTORS_ENABLED`, `GOSMART_DS_GRAPH_QUERY_ACTOR_POOL_SIZE`, `GOSMART_DS_EMBEDDING_ACTOR_POOL_SIZE`, `GOSMART_DS_LLM_EXPANSION_ACTOR_POOL_SIZE`).
  - Unit test suites for search actors and config caching (`tests/unit/test_search_actors.py`, `tests/unit/test_llm_config_cache.py`), bringing total isolated unit tests to 199.
- **Demonstration Usage Quota & Portal Legal/UX Enhancements (#6, #7, #10, #11, #12)**:
  - Configurable 5-hour sliding-window search & AI chat quota (`GOSMART_DS_LIMIT_PER_5H`, default `100`) enforced across REST, MCP, and Web Portal routes with localized quota badges and HTTP `429` banners.
  - Legal pages (`/terms-of-use` and `/privacy-policy`) linked from the footer and registration flow, plus non-clinical demonstration disclaimer banners on `/chat` and `/explore` and a footer documentation link.
  - Expanded AI Chat viewport container (`chat.html`) and explicit `Parent` / `Child` labels in the Explore ontology hierarchy view.
- **CI, Operations & Documentation (#1, #13)**:
  - Linux-only GitHub Actions CI workflow (`.github/workflows/ci.yml`) triggered on `push` and `pull_request` to `dev` and `main`, running `uv sync --locked --all-groups`, `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pytest tests/unit -v` on `ubuntu-latest`.
  - Additional Neo4j Docker Compose profiles (`neo4j-local-docker/docker-compose-small.yaml`, `neo4j-local-docker/docker-compose-16G.yaml` with APOC plugin and tuned heap/pagecache), operational helper scripts (`start.sh`, `rebranch.sh`, `reload.sh`, `service-restart.sh`), and hybrid embedding search architecture documentation.

### Changed
- **Two-Wave Discovery & Parallel Graph/Vector Pipeline (#15)**:
  - Refactored `SearchService` into a Two-Wave discovery pipeline (`_execute_two_wave_discovery`) that overlaps LLM alternate phrase synthesis with deterministic code lookups, primary query embedding, and primary Clinical/DICOM candidate retrieval, hydration, and embedding, while Wave 2 fetches and embeds only delta candidates concurrently.
  - Parallelized NLU code reverse lookups (`ClinicalNLUService.prepare_parse_async`), multi-phrase discovery, code-intent resolution, and related-concept attachment (`find_related_concepts`, `_attach_related_to_hits`).
  - Accelerated L2 normalization and cosine similarity using C-backed `math.sumprod`.
- **Hybrid Lucene + Runtime Vector Reranking (#8)**:
  - Consolidated Clinical and DICOM semantic search onto Lucene full-text candidate retrieval with on-the-fly in-memory embedding reranking across all DICOM entity types (`DicomElement`, `DicomCIOD`, `DicomModule`, `DicomMacro`, `DicomSOPClass`, `DicomConfidentialityProfile`) and Clinical `Concept` nodes.
- **Default Google AI Studio Provider (#9)**:
  - Switched default embedding and inference LLM providers to Google AI Studio (`googleai` with `gemini-embedding-2` and `gemini-3.1-flash-lite`) while retaining full `ollama` and `vertexai` support.
- **Cypher 25 Native `SEARCH` Queries (#4)**:
  - Migrated Neo4j full-text index queries to Cypher 25 native `SEARCH` syntax with headroom-scaled index limits.

### Fixed
- Fixed DICOM search queries to use dynamic `Modality` property lookup instead of static assumptions (#4).

### Removed
- Removed persisted Neo4j `Embedding` nodes, HNSW vector index schema (`embedding_schema.cypher`), and ingestion-time embedding generation in favor of zero-storage runtime vector reranking and ephemeral in-memory caching (#8).

## [0.1.0] - 2026-11-28

### Added
- **FastAPI Service & CLI (`gosmart-ds` / `gosmart-dictionary-service`)**:
  - Versioned REST API (`/api/v1/health`, `/api/v1/auth/*`, `/api/v1/chat`) with OpenAPI documentation (`/docs`), `X-Request-ID` propagation, and `structlog` JSON/console logging with 7-day rotation.
  - CLI subcommands for `serve`, `mcp`, `bootstrap`, `ingest-dicom`, and `ingest-clinical-terms`.
- **Neo4j Knowledge Graph & Schema Management**:
  - Async/sync `Neo4jClient` driver wrapper and allowlisted Cypher DDL schema loader (`system_schema.cypher`, `embedding_schema.cypher`, `dicom_schema.cypher`, `clinical_schema.cypher`).
  - Auditable graph domain models with deterministic ID generation (`Auditable`, `SystemNode`, `GroupNode`, `UserNode`, `AuthenticatorNode`, `LLM_Config`, `Embedding`, DICOM nodes/relations, and Clinical terminology nodes/relations).
  - Local Docker Compose environment (`neo4j-local-docker/`) for Neo4j development.
- **Terminology Ingestion & Actor Concurrency**:
  - Pykka `ThreadingActor` pipelines (`DicomIngestionActor`, `ClinicalTermsIngestionActor`, `EmbeddingActor`) for background ingestion and vector embedding generation.
  - Innolitics DICOM standard seed ingester (`DicomIngesterService`) and streaming OHDSI Athena clinical terms ingester (`ClinicalTermsIngesterService`) supporting `full` and `demo-core` profiles.
- **Clinical NLU, Hybrid Search & Grounded AI Chat**:
  - `ClinicalNLUService` integrating `gosmart-clinical-nlu` (spaCy `textcat` + `entity_ruler` intent bundle in `nlu_models/intent_models.zip`, `find_coding_schema` entry point, and training corpus under `training/`) with Neo4j schema availability alerts, reverse-lookup query rewriting, and optional Genkit LLM alternate phrase synthesis.
  - Unified `SearchService` combining deterministic exact code/tag lookups, Lucene full-text search, HNSW vector similarity reranking, `[:IS_A]` / `[:MAPS_TO]` traversal, crosswalks, subsumption checks, and entity neighborhood inspection.
  - `DictionaryChatService` and `EmbeddingService` powered by Genkit (`ollama`, `vertexai`, `googleai`) with encrypted/env-referenced `LLM_Config` management (`LLMConfigService`).
- **Model Context Protocol (MCP) Server**:
  - `mcp_service` exposing 15 dictionary, ontology, chat, session, health, and admin `LLM_Config` tools across Streamable HTTP (`/mcp`), SSE (`/mcp-sse`), and `STDIO` transports with stateful `MCPSessionContextStore` memory and API key / JWT / session cookie authentication.
- **Multi-Page Web Portal (`/web`)**:
  - Server-rendered Jinja2 portal (`/`, `/register`, `/verify-email`, `/login`, `/keys`, `/chat`, `/explore`) with Brevo transactional email verification (`EmailService`), `DEV_MODE` local verification fallback, API key management, interactive MCP client config generator (Cursor, Claude Code, Claude Desktop, Gemini CLI, Antigravity), and automatic/toggleable Light & Dark mode.
- **Testing & Documentation**:
  - Isolated unit test suite (`tests/unit`, 173 tests) and offline-aware Neo4j integration test suite (`tests/integration`).
  - Zensical documentation site (`docs/zensical/`), architecture design notes (`docs/design_notes/`), and interactive Jupyter playgrounds (`notebooks/`).

[Unreleased]: https://github.com/gosmart-health/gosmart-dictionary-service/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/gosmart-health/gosmart-dictionary-service/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/gosmart-health/gosmart-dictionary-service/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/gosmart-health/gosmart-dictionary-service/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/gosmart-health/gosmart-dictionary-service/releases/tag/v0.1.0
