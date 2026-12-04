# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Linux-only GitHub Actions CI workflow (`.github/workflows/ci.yml`) triggered on `push` and `pull_request` to `dev` and `main`, running `uv sync --locked --all-groups`, `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pytest tests/unit -v` on `ubuntu-latest`.
- Development and CI workflow documentation in `README.md`.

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

[Unreleased]: https://github.com/gosmart-health/gosmart-dictionary-service/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/gosmart-health/gosmart-dictionary-service/releases/tag/v0.1.0
