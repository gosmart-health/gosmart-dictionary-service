# Implementation Plan: Switch Embeddings & LLM Inference to Google AI Studio (`gemini-embedding-2` & `gemini-3.1-flash-lite`)

## Goal

Migrate GoSmart Dictionary Service's default runtime vector embeddings and LLM inference from local Ollama (`embeddinggemma-2:270m`, `gemma4:e2b`) to **Google AI Studio (`googleai`)** via Genkit:

1. **Runtime Vector Embeddings (`embedding-v1`)**: Use `googleai/gemini-embedding-2` with `output_dimensionality=768` and task-type-aware embedding (`RETRIEVAL_QUERY` for search queries vs. `RETRIEVAL_DOCUMENT` + optional `title` for dictionary candidate documents).
2. **Global LLM Inference (`inference-v1`)**: Use `googleai/gemini-3.1-flash-lite` for both NLU alternate phrase synthesis (`ClinicalNLUService`) and grounded Dictionary AI Chat (`DictionaryChatService`).

---

## Confirmed Design Decisions

1. **Query vs. Document Embedding Semantics (Provider-Aware)**:
   - On **`googleai` / `vertexai`**, pass Genkit `EmbeddingConfig(task_type=..., output_dimensionality=..., title=...)` natively via `ai.embed_many(..., config=...)`:
     - `task_type="RETRIEVAL_QUERY"` for user search queries, expanded NLU search phrases, and related-concept modifier queries.
     - `task_type="RETRIEVAL_DOCUMENT"` (and optional `title`) for candidate dictionary documents (Clinical `:Concept` and DICOM entities).
   - On **`ollama`**, apply the explicit prompt prefixes when `ollama` is configured:
     - Query (`RETRIEVAL_QUERY`): `f"task: search result | query: {text}"`
     - Document (`RETRIEVAL_DOCUMENT`): `f"title: {title if title else 'none'} | text: {text}"`
   - Also expose convenience async helpers `embed_document(text, config, *, title=None)` and `embed_query(query, config)` on `EmbeddingService`.
2. **Global Inference Model (`inference-v1`)**:
   - Switch `inference-v1` globally to `googleai` / `gemini-3.1-flash-lite`, so both NLU query expansion and AI Chat share the same configured inference backend.
3. **Google AI Studio API Key Configuration**:
   - Add `GOSMART_DS_GOOGLE_AI_API_KEY` to `Settings` with `AliasChoices("GOSMART_DS_GOOGLE_AI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY")` so `.env` values are always picked up by `pydantic-settings`.
   - When `provider in {"googleai", "gemini"}`, prefer `GOOGLE_AI_API_KEY` and fall back to `VERTEX_AI_API_KEY` if only the Vertex key is configured.
4. **Codebase Defaults & Documentation**:
   - Update defaults in `core/config.py`, `.env.example`, `README.md`, and docs under `./docs` from `ollama` (`embeddinggemma-2:270m`, `gemma4:e2b`) to `googleai` (`gemini-embedding-2` @ `768` dims, `gemini-3.1-flash-lite`).
   - Re-running `gosmart-ds bootstrap` (or `gosmart-dictionary-service bootstrap`) idempotently updates existing `:LLM_Config` nodes (`embedding-v1`, `inference-v1`) in Neo4j via `MERGE ... ON MATCH SET`.

---

## Proposed Code Changes

### 1. Configuration, Security & Seeded `:LLM_Config` Models

- **[`src/gosmart_dictionary_service/core/config.py`](./src/gosmart_dictionary_service/core/config.py)** (`Settings`):
  - Update defaults:
    - `VECTOR_EMBED_PROVIDER`: `"ollama"` -> `"googleai"`
    - `VECTOR_EMBED_MODEL`: `"embeddinggemma-2:270m"` -> `"gemini-embedding-2"`
    - `VECTOR_EMBED_DIMENSIONS`: keep `768` (supported `128`–`3072` on `gemini-embedding-2`)
    - `INFERENCE_PROVIDER`: `"ollama"` -> `"googleai"`
    - `INFERENCE_MODEL`: `"gemma4:e2b"` -> `"gemini-3.1-flash-lite"`
  - Add `GOOGLE_AI_API_KEY: Optional[SecretStr]` with `validation_alias=AliasChoices("GOSMART_DS_GOOGLE_AI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY")`.
  - Update field descriptions for embedding, inference, and Vertex/Google AI keys.
- **[`src/gosmart_dictionary_service/core/security.py`](./src/gosmart_dictionary_service/core/security.py)** (`_lookup_env_or_settings`):
  - Extend `Settings` fallback beyond `GOSMART_DS_*` so `${GEMINI_API_KEY}`, `${GOOGLE_API_KEY}`, and `${GOOGLE_GENAI_API_KEY}` also resolve from `get_settings().GOOGLE_AI_API_KEY` when defined only in `.env` (not exported in `os.environ`).
- **[`src/gosmart_dictionary_service/model/llm_config.py`](./src/gosmart_dictionary_service/model/llm_config.py)**:
  - Add `GOOGLE_AI_API_KEY_ENV_REF = "${GOSMART_DS_GOOGLE_AI_API_KEY}"`.
  - Update `build_default_embedding_llm_config` and `build_default_inference_llm_config`:
    - When `provider in {"googleai", "gemini"}`, set `api_key` to `GOOGLE_AI_API_KEY_ENV_REF` if `cfg.GOOGLE_AI_API_KEY` is set, else `VERTEX_AI_API_KEY_ENV_REF` if `cfg.VERTEX_AI_API_KEY` is set, else `""`.
    - When `provider == "vertexai"`, set `api_key` to `VERTEX_AI_API_KEY_ENV_REF` if `cfg.VERTEX_AI_API_KEY` is set (falling back to `GOOGLE_AI_API_KEY_ENV_REF` if only Google AI key is set), else `""`.
  - Add a shared helper `resolve_provider_api_key(config: LLM_Config, settings: Settings) -> str` so `EmbeddingService`, `ClinicalNLUService`, and `DictionaryChatService` share the exact same fallback resolution (`config.resolve_api_key()` -> `settings.GOOGLE_AI_API_KEY` / `settings.VERTEX_AI_API_KEY`) when an `LLM_Config` node has an empty `api_key` string and `.env` provides the key.

### 2. Task-Type-Aware Runtime Embeddings (`model/embedding.py`, `service/embedding_service.py`)

- **[`src/gosmart_dictionary_service/model/embedding.py`](./src/gosmart_dictionary_service/model/embedding.py)**:
  - Export `EmbeddingTaskType = Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY", "SEMANTIC_SIMILARITY", "CLASSIFICATION", "CLUSTERING"]` (default `"RETRIEVAL_DOCUMENT"`).
- **[`src/gosmart_dictionary_service/service/embedding_service.py`](./src/gosmart_dictionary_service/service/embedding_service.py)**:
  - Update `_get_or_create_genkit_client(self, config: LLM_Config)` to resolve API key via `resolve_provider_api_key(config, self.settings)` so `.env`-loaded `GOSMART_DS_GOOGLE_AI_API_KEY` / `GEMINI_API_KEY` works even when `LLM_Config.api_key` is blank; retain `(ai, embedder_ref)` return value with canonical `EmbedderRef` (`googleai/gemini-embedding-2`, etc.).
  - Update `compute_vectors` and `compute_vectors_sync` signatures:
    ```python
    async def compute_vectors(
        self,
        texts: Sequence[str],
        config: LLM_Config,
        *,
        task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT",
        titles: Optional[Sequence[Optional[str]]] = None,
    ) -> List[List[float]]:
    ```
  - Validate `titles` length matches `texts` when `titles` is provided.
  - Provider handling in `compute_vectors`:
    - **`googleai` / `gemini` / `vertexai`**: pass `config=EmbeddingConfig(task_type=task_type, output_dimensionality=output_dim, title=...)` directly to `ai.embed_many(...)` so `RETRIEVAL_QUERY` and `RETRIEVAL_DOCUMENT` are properly differentiated by Google GenAI. If distinct non-`None` `titles` are provided in a batch for `RETRIEVAL_DOCUMENT`, group by `title` and run `embed_many` concurrently via `asyncio.gather`, preserving input ordering.
    - **`ollama`**: format inputs with task prefixes (`f"task: search result | query: {t}"` for `RETRIEVAL_QUERY`, `f"title: {title or 'none'} | text: {t}"` for `RETRIEVAL_DOCUMENT`) and call `ai.embed_many(embedder=embedder_ref, content=formatted_texts)`.
  - Add convenience methods on `EmbeddingService`:
    - `async def embed_document(self, text: str, config: LLM_Config, *, title: Optional[str] = None) -> List[float]`
    - `async def embed_query(self, query: str, config: LLM_Config) -> List[float]`

### 3. Search Query vs. Document Separation (`service/search_service.py`)

- **[`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py)**:
  - Update `_safe_embed_texts` to accept `task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT"` and forward it to `self.embedding_service.compute_vectors(texts, embed_cfg, task_type=task_type)`.
  - Update `_execute_multi_phrase_discovery`: embed `phrase_texts` with `task_type="RETRIEVAL_QUERY"`.
  - Update `_rerank_candidates_in_memory`:
    - When `precomputed_query_vec` is provided, embed `missing_texts` with `task_type="RETRIEVAL_DOCUMENT"`.
    - When `precomputed_query_vec` is `None` (single-phrase mode), embed `[query_text]` with `task_type="RETRIEVAL_QUERY"` and `missing_texts` with `task_type="RETRIEVAL_DOCUMENT"` concurrently via `asyncio.gather` rather than concatenating query + documents into one `RETRIEVAL_DOCUMENT` batch.
  - Update `_rerank_related_with_embeddings`: embed `[modifier_text]` with `task_type="RETRIEVAL_QUERY"` and candidate `texts` with `task_type="RETRIEVAL_DOCUMENT"` concurrently via `asyncio.gather`.

### 4. Inference Services (`service/nlu_service.py`, `service/chat_service.py`)

- **[`src/gosmart_dictionary_service/service/nlu_service.py`](./src/gosmart_dictionary_service/service/nlu_service.py)** (`_get_or_create_genkit_client`):
  - Resolve API key via `resolve_provider_api_key(config, self.settings)` so `.env` `GOSMART_DS_GOOGLE_AI_API_KEY` / `GEMINI_API_KEY` works out of the box.
  - Update comments referencing `gemma4:e2b` to reflect `inference-v1` / `gemini-3.1-flash-lite`.
- **[`src/gosmart_dictionary_service/service/chat_service.py`](./src/gosmart_dictionary_service/service/chat_service.py)** (`_get_or_create_genkit_client`):
  - Resolve API key via `resolve_provider_api_key(config, self.settings)`.

### 5. Environment Template, Documentation & Unit Tests

- **[`.env.example`](./.env.example)**:
  - Set `GOSMART_DS_VECTOR_EMBED_PROVIDER=googleai`, `GOSMART_DS_VECTOR_EMBED_MODEL=gemini-embedding-2`, `GOSMART_DS_VECTOR_EMBED_DIMENSIONS=768`, `GOSMART_DS_INFERENCE_PROVIDER=googleai`, `GOSMART_DS_INFERENCE_MODEL=gemini-3.1-flash-lite`.
  - Add `# GOSMART_DS_GOOGLE_AI_API_KEY=your-gemini-ai-studio-api-key` and clarify Ollama/Vertex AI overrides as optional comments.
- **Documentation (`AGENTS.md` §1)**:
  - Update [`README.md`](./README.md), [`docs/design_notes/architecture.md`](./docs/design_notes/architecture.md), [`docs/zensical/docs/architecture.md`](./docs/zensical/docs/architecture.md), and [`docs/zensical/docs/getting-started/index.md`](./docs/zensical/docs/getting-started/index.md) with the new Google AI Studio defaults, `GOSMART_DS_GOOGLE_AI_API_KEY`, query vs. document `task_type` behavior, and note on re-running `gosmart-ds bootstrap` to update existing Neo4j `:LLM_Config` nodes.
- **Tests (`AGENTS.md` §3–4)**:
  - [`tests/unit/test_embedding_service.py`](./tests/unit/test_embedding_service.py): Test `googleai/gemini-embedding-2` (768 dims), `EmbeddingConfig` `task_type` (`RETRIEVAL_QUERY` vs. `RETRIEVAL_DOCUMENT`) and `title`, `embed_document` / `embed_query`, `ollama` prompt prefix formatting, and `.env`/`Settings` `GOOGLE_AI_API_KEY` fallback.
  - [`tests/unit/test_system_group_llm_config.py`](./tests/unit/test_system_group_llm_config.py): Test new `googleai` defaults (`gemini-embedding-2`, `gemini-3.1-flash-lite`), `GOOGLE_AI_API_KEY_ENV_REF` + `VERTEX_AI_API_KEY` fallback, `${GEMINI_API_KEY}` Settings resolution, and explicit Ollama overrides.
  - [`tests/unit/test_search_service.py`](./tests/unit/test_search_service.py): Update `_FakeEmbeddingService` to record `task_type`, assert query phrases/single queries use `RETRIEVAL_QUERY`, candidate documents use `RETRIEVAL_DOCUMENT`, and verify single-phrase and multi-phrase caching behavior.
  - Update assertions in [`tests/unit/test_chat_service.py`](./tests/unit/test_chat_service.py), [`tests/unit/test_auth_api.py`](./tests/unit/test_auth_api.py), [`tests/unit/test_web_portal.py`](./tests/unit/test_web_portal.py), and [`tests/unit/test_nlu_service.py`](./tests/unit/test_nlu_service.py) where needed for default settings/provider coverage.

---

## Verification Plan

1. **Ruff Lint & Format Gate (`AGENTS.md` §2)**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   ```
2. **Unit Test Suite**:
   ```bash
   uv run pytest tests/unit -v
   ```
3. **Documentation Build**:
   ```bash
   uv run --group docs zensical build --strict --clean
   ```
4. **Live Smoke Check (optional if `GOSMART_DS_GOOGLE_AI_API_KEY` and Neo4j are active)**:
   - Run `uv run gosmart-ds bootstrap` to update `embedding-v1` and `inference-v1` in Neo4j, and verify `embed_query` / `embed_document` vector lengths (768) and NLU phrase expansion with `googleai/gemini-3.1-flash-lite`.
