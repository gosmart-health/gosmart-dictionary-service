# Gosmart.Health Dictionary Service (GoSmart DS)

Terminology dictionary and ontology graph service for the Gosmart.Health
platform: a FastAPI API, Model Context Protocol (MCP) server, and multi-page
HTML web portal backed by a Neo4j knowledge graph, Brevo email registration,
and Genkit-powered LLM flows for terminology resolution and enrichment.

## Stack

| Concern     | Module                                                           |
|-------------|------------------------------------------------------------------|
| API & Web   | [`fastapi`](https://fastapi.tiangolo.com/) + `uvicorn[standard]` + `jinja2` |
| MCP Server  | [`mcp`](https://modelcontextprotocol.io/) (`mcp>=2.3,<3`; Streamable HTTP `/mcp`, SSE `/mcp-sse`, CLI `STDIO`) |
| Auth & Mail | `argon2-cffi`, `pyjwt`, `httpx` + [Brevo API](https://developers.brevo.com/) |
| Config      | [`pydantic-settings`](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) (`GOSMART_DS_*`) |
| Logging     | [`structlog`](https://www.structlog.org/) + 7-day rotating JSON file logs |
| LLM flows   | [`genkit`](https://python.api.genkit.dev/) (`genkit-ollama`, `genkit-google-genai`) |
| NLU         | `gosmart-clinical-nlu` (spaCy `textcat` + `entity_ruler` intent plugin + Genkit query expansion) |
| Models      | [`gosmart-models`](https://github.com/gosmart-health/gosmart-models) (`models.dictionary` shared Pydantic v2 REST contracts) |
| Graph store | [`neo4j`](https://neo4j.com/docs/python-manual/current/)         |
| Concurrency | [`pykka`](https://pykka.readthedocs.io/) (Actor Model)           |
| Docs site   | [`zensical`](https://zensical.org/) (`docs` dependency group)    |

## Requirements

- Python 3.14 (pinned in [`.python-version`](./.python-version))
- [uv](https://docs.astral.sh/uv/)
- Neo4j `2026.09+` (Cypher 25 native `SEARCH` clause for Lucene full-text index queries)

## Project layout

```
gosmart-dictionary-service/
├── .github/workflows/
│   ├── ci.yml                         # Linux CI workflow (Ruff lint/format + isolated unit tests)
│   └── docker-release.yml             # Multi-arch Linux Docker build (PR validation + optional release)
├── docker/                            # Dockerfile, compose, and release script (imanabu/gosmart-dictionary-service)
├── pyproject.toml                     # Project metadata, dependencies, NLU entry points, tool config
├── .env.example                       # Sample GOSMART_DS_* configuration
├── training/                          # spaCy NLU training corpus (`config.json`, `find_coding_schema/`, `find_dicom_node/`)
├── nlu_models/                        # Trained `gosmart-clinical-nlu` spaCy bundle (`intent_models.zip`)
├── devop-scripts/                     # Operational scripts (`nlu-train.sh`)
├── notebooks/                         # Interactive Jupyter playgrounds (DICOM & Clinical Terms)
├── src/
│   └── gosmart_dictionary_service/    # Importable package (src layout)
│       ├── __init__.py                # Package docstring + __version__
│       ├── __main__.py                # CLI (`gosmart-ds serve | mcp | bootstrap | ingest-dicom | ingest-clinical-terms`)
│       ├── main.py                    # FastAPI app factory, lifespan, MCP mounts, static assets & web mount
│       ├── core/                      # Settings (`GOSMART_DS_*`), security, auth deps & structlog
│       ├── db/                        # Neo4j async/sync driver & Cypher schema loader/DDL
│       ├── api/                       # Versioned REST endpoints (`/api/v1/health`, `/auth`, `/chat`, `/dicom`)
│       ├── web/                       # Multi-page HTML portal (Jinja2 templates + static CSS/JS)
│       ├── actor/                     # Pykka ThreadingActors (Ingestion + GraphQuery/Embedding/LLMExpansion pools)
│       ├── ingestor/                  # Batched Neo4j dictionary ingesters (DicomIngesterService, ClinicalTermsIngesterService)
│       ├── model/                     # Pydantic domain models (System, Auth, LLM_Config, Embedding, Search, DICOM, Clinical)
│       ├── nlu/                       # External `gosmart-clinical-nlu` intent specs (`find_coding_schema`, `find_dicom_node`)
│       └── service/                   # Core business services (System, User, Email, Chat, LLMConfig, Embedding, Search, ClinicalNLU, MCP)
├── tests/
│   ├── conftest.py                    # Shared fixtures (TestClient)
│   ├── unit/                          # Unit tests
│   └── integration/                   # Live Neo4j integration tests (auto-skip when offline)
└── docs/
    └── zensical/                      # Documentation site source
```

> The distribution name is `gosmart-dictionary-service`; the importable package
> name is `gosmart_dictionary_service` (Python module names cannot contain
> hyphens).

## Configuration & Logging

Configuration is loaded from `.env` (and environment variables prefixed with `GOSMART_DS_`). Copy `.env.example` to `.env` to customize locally:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GOSMART_DS_HOST` | `0.0.0.0` | FastAPI host binding |
| `GOSMART_DS_PORT` | `8081` | FastAPI HTTP port |
| `GOSMART_DS_RELOAD` | `true` | Uvicorn auto-reload |
| `GOSMART_DS_DICOM_DICTIONARY_VERSION` | *(unset)* | Optional DICOM standard edition label reported by `/api/v1/dicom/health` (e.g., `2024a`; overrides graph fingerprint fallback when `:System.dicom_dictionary_version` is unset) |
| `GOSMART_DS_DEV_MODE` | `false` | Allow startup if Neo4j is unreachable; enables local verification link fallback when `GOSMART_DS_BREVO_API_KEY` is unset |
| `GOSMART_DS_MCP_ENABLED` | `true` | Mount Model Context Protocol (MCP) Streamable HTTP and SSE transports on FastAPI |
| `GOSMART_DS_MCP_MOUNT_PATH` | `/mcp` | FastAPI mount path for Streamable HTTP MCP transport (serves both `/mcp` and `/mcp/` without redirect) |
| `GOSMART_DS_MCP_SSE_MOUNT_PATH` | `/mcp-sse` | FastAPI mount path for Server-Sent Events (SSE) MCP transport |
| `GOSMART_DS_MCP_SESSION_TTL_SEC` | `3600` | Sliding idle TTL (seconds) for interactive MCP session context and HTTP session auth bindings |
| `GOSMART_DS_MCP_MAX_SESSIONS` | `500` | Maximum active interactive MCP session contexts retained in memory (LRU eviction) |
| `GOSMART_DS_MCP_MAX_HISTORY_TURNS` | `20` | Maximum conversational messages stored per interactive MCP session (`2`–`100`) |
| `GOSMART_DS_MCP_ALLOWED_HOSTS` | *(unset)* | Optional comma-separated extra `Host` header patterns permitted by MCP DNS-rebinding protection (e.g., `dictionary.gosmart.health,*.gosmart.health`) |
| `GOSMART_DS_DB_CONNECTION_URI` | `bolt://localhost:7688` | Dedicated Neo4j Bolt URI |
| `GOSMART_DS_VECTOR_EMBED_PROVIDER` | `googleai` | Default embedding provider (`googleai`, `vertexai`, `ollama`) |
| `GOSMART_DS_VECTOR_EMBED_SERVER_URL` | `http://localhost:11434` | Default Ollama/custom embedding server URL (ignored for `googleai`/`vertexai`) |
| `GOSMART_DS_VECTOR_EMBED_MODEL` | `gemini-embedding-2` | Default vector embedding model name |
| `GOSMART_DS_VECTOR_EMBED_DIMENSIONS` | `768` | Output vector dimensionality (`128`–`3072` for `gemini-embedding-2`) for runtime semantic reranking |
| `GOSMART_DS_VECTOR_EMBED_TAG` | `embedding-v1` | Default `LLM_Config.tag` seeded for embeddings |
| `GOSMART_DS_INFERENCE_PROVIDER` | `googleai` | Default inference provider (`googleai`, `vertexai`, `ollama`) |
| `GOSMART_DS_INFERENCE_SERVER_URL` | `http://localhost:11434` | Default Ollama/custom inference server URL (ignored for `googleai`/`vertexai`) |
| `GOSMART_DS_INFERENCE_MODEL` | `gemini-3.1-flash-lite` | Default inference model name |
| `GOSMART_DS_INFERENCE_TAG` | `inference-v1` | Default `LLM_Config.tag` seeded for inference |
| `GOSMART_DS_NLU_MODEL_PATH` | `./nlu_models/intent_models.zip` | Path to the trained `gosmart-clinical-nlu` spaCy model bundle |
| `GOSMART_DS_NLU_LLM_EXPANSION_ENABLED` | `true` | Enable LLM alternate search phrase synthesis (`gemini-3.1-flash-lite`) during NLU parsing |
| `GOSMART_DS_NLU_MAX_ALTERNATE_PHRASES` | `3` | Maximum alternate clinical/DICOM search phrases synthesized per query |
| `GOSMART_DS_NLU_SCHEMA_CACHE_TTL_SEC` | `60` | TTL (seconds) for caching active Neo4j loaded coding schemas during NLU schema checks |
| `GOSMART_DS_SEARCH_ACTORS_ENABLED` | `true` | Enable bounded Pykka `ThreadingActor` pools for concurrent Neo4j read queries, embeddings, and LLM query expansion |
| `GOSMART_DS_GRAPH_QUERY_ACTOR_POOL_SIZE` | `8` | Worker pool size for `GraphQueryActor` (sync Neo4j Bolt read transactions) |
| `GOSMART_DS_EMBEDDING_ACTOR_POOL_SIZE` | `4` | Worker pool size for `EmbeddingActor` (persistent per-actor Genkit event loops + shared vector cache) |
| `GOSMART_DS_LLM_EXPANSION_ACTOR_POOL_SIZE` | `4` | Worker pool size for `LLMExpansionActor` (persistent per-actor Genkit event loops) |
| `GOSMART_DS_LLM_CONFIG_CACHE_TTL_SEC` | `60` | TTL (seconds) for caching active Neo4j `LLM_Config` records resolved by tag |
| `GOSMART_DS_EMBEDDING_CACHE_MAX_SIZE` | `4096` | Maximum ephemeral runtime vectors cached in memory (LRU eviction; `0` disables cache) |
| `GOSMART_DS_EMBEDDING_CACHE_TTL_SEC` | `300` | TTL (seconds) for ephemeral in-memory runtime embedding vectors |
| `GOSMART_DS_GOOGLE_AI_API_KEY` | *(unset)* | Google AI Studio API key (also accepts `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_API_KEY`) |
| `GOSMART_DS_VERTEX_AI_API_KEY` | *(unset)* | Optional Vertex AI API key (referenced via `${GOSMART_DS_VERTEX_AI_API_KEY}`; also Google AI fallback) |
| `GOSMART_DS_VERTEX_AI_LOCATION` | `us-central1` | Default Google Cloud / Vertex AI region |
| `GOSMART_DS_VERTEX_AI_PROJECT_ID` | *(unset)* | Optional Google Cloud Project ID for Vertex AI |
| `GOSMART_DS_LLM_CONFIG_ENCRYPTION_KEY` | *(unset)* | Optional Fernet passphrase/key to encrypt literal LLM API keys at rest |
| `GOSMART_DS_JWT_SECRET_KEY` | *(dev default)* | Secret key used to sign JWT access tokens and browser session cookies (set a strong 32+ char value in production) |
| `GOSMART_DS_API_KEY_PREFIX` | `gs_dict_` | Prefix used for generated `X-API-Key` credentials |
| `GOSMART_DS_SESSION_COOKIE_NAME` | `gosmart_ds_session` | `HttpOnly` session cookie name for the HTML web portal |
| `GOSMART_DS_SESSION_COOKIE_SECURE` | `false` | Set `true` behind HTTPS / Cloudflare so session cookies require TLS |
| `GOSMART_DS_BREVO_API_KEY` | *(unset)* | Brevo transactional email API key (`api-key` header) for account verification emails; in `DEV_MODE=true` when unset, verification links are logged and displayed locally |
| `GOSMART_DS_BREVO_API_URL` | `https://api.brevo.com/v3/smtp/email` | Brevo transactional email API endpoint URL |
| `GOSMART_DS_BREVO_SENDER_EMAIL` | `no-reply@gosmart.health` | Verified sender email address for Brevo transactional emails |
| `GOSMART_DS_BREVO_SENDER_NAME` | `GoSmart Health Dictionary Service` | Sender display name for Brevo transactional emails |
| `GOSMART_DS_PUBLIC_BASE_URL` | `http://127.0.0.1:8081` | Public origin URL used to construct `/verify-email?token=...` links |
| `GOSMART_DS_EMAIL_VERIFICATION_EXPIRE_HOURS` | `24` | Expiration window (hours) for registration verification links |
| `GOSMART_DS_LIMIT_PER_5H` | `100` | Maximum LLM/embedding-invoking user search & AI chat queries per 5-hour window for free (`PUBLIC`) accounts (`PAID`, `INTERNAL_SERVICE`, and `ADMIN` accounts are exempt) |
| `GOSMART_DS_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `GOSMART_DS_LOG_FORMAT` | `json` | Console renderer: `json` or `console` |
| `GOSMART_DS_LOG_DIR` | `./logs` | Rotating log file output directory |
| `GOSMART_DS_LOG_FILE` | `gosmart_ds.log` | Base filename for JSON rotating logs |
| `GOSMART_DS_LOG_ROTATION_DAYS` | `7` | Rotation interval in days |
| `GOSMART_DS_LOG_BACKUP_COUNT` | `8` | Number of rotated backups retained |
| `GOSMART_DS_LOG_TO_FILE` | `true` | Enable rotating JSON file logging |

## Getting started

```bash
# Install runtime + dev + docs dependencies
uv sync --all-groups

# Start the API + remote MCP server (default port 8081; mounts /mcp and /mcp-sse)
uv run python -m gosmart_dictionary_service
# ...or explicitly via CLI
uv run gosmart-ds serve

# Start standalone MCP server over STDIO (for Claude Desktop, Cursor, PyCharm, or local agents)
uv run gosmart-ds mcp
# ...or run standalone Streamable HTTP / SSE MCP transport
uv run gosmart-ds mcp --transport streamable-http --host 127.0.0.1 --port 8082

# Bootstrap Neo4j schema + :System + 'GoSmart Health' :Group + default :LLM_Config nodes
uv run gosmart-ds bootstrap

# Validate DICOM seed files (dry run — zero DB writes)
uv run gosmart-ds ingest-dicom --source-dir ./data-source/dicom --dry-run

# Ingest DICOM standard dictionary into Neo4j (indexed by Neo4j Lucene full-text indexes; semantic reranking runs in memory at query time)
uv run gosmart-ds ingest-dicom --source-dir ./data-source/dicom --bootstrap --dictionary-version 2024a

# Validate OHDSI Athena clinical terms CSVs (dry run — zero DB writes)
uv run gosmart-ds ingest-clinical-terms --source-dir ./data-source/clinical-terms --profile full --dry-run

# Ingest full clinical graph (SNOMED, LOINC, ICD10CM, UCUM; ~1.50M concepts — recommended 32 GB Neo4j host)
uv run gosmart-ds ingest-clinical-terms --source-dir ./data-source/clinical-terms --profile full --bootstrap

# Ingest reduced demo-core clinical graph (~455k valid concepts across Condition/Measurement/Procedure/Anatomy/Unit — fits 8 GB Linux VM)
uv run gosmart-ds ingest-clinical-terms --source-dir ./data-source/clinical-terms --profile demo-core --bootstrap
```

### Docker & Container Release

Container build files, compose configuration, and the release script live under [`./docker/`](./docker/) (see [`docker/README.md`](./docker/README.md) for full details).

```bash
# Build for your local host architecture and load into local Docker
./docker/release.sh --load

# Multi-arch Linux build validation (linux/amd64,linux/arm64, build-only)
./docker/release.sh

# Build and push public image to Docker Hub (imanabu/gosmart-dictionary-service)
./docker/release.sh --push --latest
```

### Training the spaCy NLU Model (`gosmart-clinical-nlu`)

GoSmart DS registers the `find_coding_schema` ([`src/gosmart_dictionary_service/nlu/find_coding_schema.py`](./src/gosmart_dictionary_service/nlu/find_coding_schema.py)) and `find_dicom_node` ([`src/gosmart_dictionary_service/nlu/find_dicom_node.py`](./src/gosmart_dictionary_service/nlu/find_dicom_node.py)) intent plugins via the `gosmart_clinical_nlu.intents` entry point with training data under [`training/find_coding_schema/`](./training/find_coding_schema/) and [`training/find_dicom_node/`](./training/find_dicom_node/):

```bash
# List discovered built-in and external intents
uv run gosmart-clinical-nlu list-intents

# Train the intent bundle into nlu_models/intent_models.zip
./devop-scripts/nlu-train.sh

# Inspect and smoke-test the trained bundle
uv run gosmart-clinical-nlu inspect --model nlu_models/intent_models.zip
uv run gosmart-clinical-nlu parse --model nlu_models/intent_models.zip "Look up DICOM (0008, 0010)"
```

### Unified Search & Clinical NLU Service

`SearchService` ([`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py)) pairs with `ClinicalNLUService` ([`src/gosmart_dictionary_service/service/nlu_service.py`](./src/gosmart_dictionary_service/service/nlu_service.py)) to run every query through a 5-stage grounded discovery pipeline:

1. **Trained spaCy NLU Extraction**: Loads `nlu_models/intent_models.zip` via `gosmart-clinical-nlu` to extract coding schemas, clinical codes, DICOM tags/UIDs (`find_coding_schema`), and DICOM graph node types (`find_dicom_node`: `DicomCIOD`, `DicomModule`, `DicomMacro`, `DicomSOPClass`, `DicomConfidentialityProfile`, `DicomElement`), stripping node-type specifiers to isolate the target subject phrase and dynamically alerting callers via `SearchResponse.warnings` when a mentioned schema is not loaded in the active Neo4j database.
2. **Deterministic Exact Hits (`score = 1.0`)**: Resolved codes/tags remain at the top of `hits` with `MatchSource.EXACT_CODE` (unknown codes in loaded schemas emit a warning and are skipped so raw numbers are never hallucinated).
3. **Reverse-Lookup Query Rewriting**: Replaces extracted code spans in the query string with their human-readable Neo4j `Concept.display` / `DicomElement.name` (`nlu.rewritten_query`).
4. **Wave 1 Concurrent Discovery + LLM Alternate Phrase Synthesis (`gemini-3.1-flash-lite`)**: Dispatches LLM synonym synthesis (`LLMExpansionActor` pool over active `inference-v1` `LLM_Config`) concurrently alongside deterministic exact lookups, primary query embedding (`EmbeddingActor` pool with LRU/TTL vector cache), and primary Clinical/DICOM Neo4j full-text + parent convergence retrieval (`GraphQueryActor` pool).
5. **Wave 2 Synthesized Discovery & Discounted Hybrid Aggregation**: Runs synthesized phrases concurrently across Neo4j Clinical + DICOM indexes, batch-embeds only newly discovered delta candidates (`math.sumprod` C-accelerated cosine similarity), and aggregates discovered matches beneath deterministic hits at discounted probabilities (`<= 0.85`), with concurrent `find_related_concepts` enrichment when `include_related=true`.

```python
from gosmart_dictionary_service.model.search import ResponseFormat, SearchEntityType
from gosmart_dictionary_service.service.search_service import search_service

# Unified natural-language search (NLU + LLM expansion + Lucene + [:IS_A] convergence + embedding rerank)
res = await search_service.search("acute pneumonia", entity_types=[SearchEntityType.CONCEPT])

# Code lookup + automatic reverse-lookup & cross-domain (Clinical + DICOM) discovery
disc = await search_service.search("LOINC 87279-6")

# Forward + reverse + 2-hop shared-axis related concept aggregation
rel = await search_service.search("Find something related to LOINC 87279-6")
compact_mcp_payload = rel.to_wire(ResponseFormat.COMPACT)
```

Interactive Jupyter playgrounds:
- [`notebooks/dicom_graph_playground.ipynb`](./notebooks/dicom_graph_playground.ipynb)
- [`notebooks/clinical_terms_playground.ipynb`](./notebooks/clinical_terms_playground.ipynb)

### MCP Server & Interactive Sessions

`mcp_service` ([`src/gosmart_dictionary_service/service/mcp_service.py`](./src/gosmart_dictionary_service/service/mcp_service.py)) exposes 15 native MCP tools modeled on the `/explore` and `/chat` web workflows with stateful multi-turn session memory (`MCPSessionContextStore`):

- **Transports & Authentication**:
  - **Streamable HTTP**: `http://127.0.0.1:8081/mcp` (serves both `/mcp` and `/mcp/` directly without `307` redirects)
  - **SSE**: `http://127.0.0.1:8081/mcp-sse`
  - **Local STDIO**: `uv run gosmart-ds mcp` (structured logs routed to `stderr` so `stdout` stays pure JSON-RPC)
  - Remote `/mcp` and `/mcp-sse` mounts authenticate via `X-API-Key: gs_dict_...`, `Authorization: Bearer gs_dict_...`, JWT `Authorization: Bearer <token>`, or browser session cookie, and automatically bind established `mcp-session-id` / SSE `session_id` sessions.
- **Interactive Stateful Context**:
  - Keyed by `(user_scope, session_id)` (resolved automatically from `mcp-session-id`, MCP connection session, or an explicit `session_id` argument).
  - Caches recent resolved entities from `search_dictionary`, `inspect_entity`, `lookup_concept`, and `lookup_dicom`, plus bounded multi-turn chat history and sticky `scope` (`auto` | `clinical` | `dicom`), so follow-up calls like `ask_dictionary_ai("What ICD-10-CM code maps to that?")` retain context across turns.
  - Inspect, change sticky scope, or reset context at any time with `manage_mcp_session(action="status" | "set_scope" | "clear")`.
- **Tool Catalog (`format="compact"` default, `format="fhir"` supported)**:
  - **Natural-Language & Explorer (`/web`-mirrored)**: `search_dictionary`, `ask_dictionary_ai`, `inspect_entity`
  - **Granular `SearchService` & Ontology**: `lookup_concept`, `lookup_dicom`, `find_related_concepts`, `expand_descendants`, `crosswalk_codes`, `check_subsumption`
  - **Session, Health & Admin `:LLM_Config`**: `manage_mcp_session`, `dictionary_health_check`, `list_llm_configurations`, `get_llm_configuration`, `upsert_llm_configuration` *(admin)*, `delete_llm_configuration` *(admin)*
- **Demonstration Usage Quota (Free Tier)**:
  - Free (`PUBLIC`) users receive `GOSMART_DS_LIMIT_PER_5H` (default `100`) LLM/embedding-invoking queries per 5-hour window (`:User.limit_rate_per_5h` remaining balance and `:User.limit_reset_epoch` UTC Unix reset timestamp, refilled automatically on login and authenticated requests).
  - Only natural-language search and AI chat queries consume 1 unit per user query (`POST /api/v1/chat`, `POST /chat`, `GET /explore?q=...`, and authenticated remote MCP `search_dictionary` / `ask_dictionary_ai`). API key management, deterministic code/tag lookups (`lookup_concept`, `lookup_dicom`), entity drill-downs (`GET /explore?id=...` / `?code=...`, `inspect_entity`), ontology traversals, and local CLI `stdio` MCP sessions are unmetered.
  - When exhausted, metered endpoints return `HTTP 429 Too Many Requests` (`Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`) and the web portal renders the exact refill time in the user's local browser timezone.

Signed-in users can generate ready-to-use MCP configuration snippets (with target file paths, **Copy JSON**, and **Download JSON**) directly on `/keys#mcp-setup` for **Cursor** (`url` in `mcp.json`), **Claude Code** (`type: "http"` + `url` in `.mcp.json`), **Claude Desktop** (`mcp-remote` in `claude_desktop_config.json`), **Gemini CLI** (`httpUrl` in `settings.json`), and **Antigravity** (`serverUrl` in `mcp_config.json`).

Example MCP client configuration (Streamable HTTP or local `stdio`):

```json
{
  "mcpServers": {
    "gosmart-dictionary-http": {
      "url": "http://127.0.0.1:8081/mcp",
      "headers": {
        "X-API-Key": "gs_dict_your_api_key"
      }
    },
    "gosmart-dictionary-stdio": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/gosmart-dictionary-service", "gosmart-ds", "mcp"]
    }
  }
}
```

### Web Portal & Endpoints

- **Web Portal (Multi-Page HTML)**:
  - Home: <http://127.0.0.1:8081/> (serves HTML to browsers; returns JSON service metadata including `mcp` and `mcp_sse` paths when `Accept: application/json` or default `*/*` is requested)
  - Account Registration: <http://127.0.0.1:8081/register>
  - Email Verification: <http://127.0.0.1:8081/verify-email>
  - Log In: <http://127.0.0.1:8081/login>
  - API Key Management & MCP Client Setup: <http://127.0.0.1:8081/keys> (includes interactive **Connect an MCP Agent** configurator with target file paths, Copy JSON, and Download JSON for Cursor, Claude Code, Claude Desktop, Gemini CLI, and Antigravity)
  - Grounded Dictionary AI Chat: <http://127.0.0.1:8081/chat> (unified Clinical + DICOM NLU grounding with scope selector, related-concept toggle, collapsible tabular FHIR citations, live remaining query counter, and local-time quota reset banner)
  - Ontology & Dictionary Explorer: <http://127.0.0.1:8081/explore> (entity drill-down inspector with FHIR coding macros, categorized relationship tables, unmetered code/neighborhood drill-downs, and an interactive **Explore Graph** canvas powered by Cytoscape.js + Mithril.js at `/explore?id=...&mode=graph` with Neo4j-style right-hand Inspector, configurable expansion width defaulting to 1 neighbor at a time, selective neighbor add, and optional collapse-chain-on-reclick mode)
  - Terms of Use: <http://127.0.0.1:8081/terms-of-use> (public legal notice emphasizing non-clinical open-source technical demonstration, no resale/API proxying, and terminology attribution)
  - Privacy Policy: <http://127.0.0.1:8081/privacy-policy> (public privacy policy with explicit do-not-submit-PHI notice and compliance contact)
- **REST API & MCP Endpoints**:
  - Interactive API docs: <http://127.0.0.1:8081/docs>
  - Health endpoint: <http://127.0.0.1:8081/api/v1/health>
  - Auth & API Keys: `/api/v1/auth/register`, `/api/v1/auth/verify-email`, `/api/v1/auth/login`, `/api/v1/auth/me`, `/api/v1/auth/keys`
  - AI Chat: `POST /api/v1/chat` (supports `scope` = `auto` | `clinical` | `dicom`, `include_related`, NLU routing metadata, warnings, drill-down citations, `quota` metadata, and `X-RateLimit-*` / `429 Retry-After` headers; authenticated via session cookie, JWT Bearer token, or `X-API-Key`)
  - Ontology Explorer Neighborhood: `GET /api/v1/explore/neighborhood` (unmetered 1-hop/2-hop `EntityNeighborhood` JSON by `id` or `code`/`vocab`/`entity_type` for interactive graph traversal; authenticated via session cookie, JWT Bearer token, or `X-API-Key`)
  - DICOM Dictionary *(shared `models.dictionary` contracts, optional auth via `X-API-Key` / Bearer JWT / cookie)*:
    - `GET /api/v1/dicom/health` (`DictionaryServiceStatus` — verifies Neo4j node count `> 0` across all 7 DICOM node labels and resolves `dictionary_version` via `:System.dicom_dictionary_version` → `GOSMART_DS_DICOM_DICTIONARY_VERSION` → deterministic healthy graph fingerprint)
    - `GET /api/v1/dicom/ciods/{sop_class_uid}` (`CiodSpecification` — resolves a SOP Class UID or case-insensitive `DicomCIOD` name/regex to its Composite IOD, Modules, and Functional Group Macros via Neo4j, including machine-readable `structured_condition` ASTs for tag-anchored `C` rules)
    - `GET /api/v1/dicom/containers/{container_id}/elements` (`list[ElementRequirementSpec]` — returns attribute requirement rules for a `DicomModule` or `DicomMacro` container with machine-readable `structured_condition` ASTs for tag-anchored `1C`/`2C` rules; supports optional `?container_type=module|macro` qualifier)
    - `GET /api/v1/dicom/elements/{tag}` (`ElementDictionaryEntry` — returns normative PS3.6 Data Element metadata, globally consistent `enumerated_values`/`defined_terms`, PS3.3 defining module references in `defining_modules`, and PS3.15 confidentiality profile flags for a tag, including repeating-group resolution)
    - `GET /api/v1/dicom/context-groups/{cid}` (`ContextGroupSpecification` — queries `DicomContextGroup` and `[:INCLUDES_CONCEPT]` concepts by CID; returns HTTP `404` when a CID is not yet ingested)
  - MCP Streamable HTTP: `POST /mcp` (and `/mcp/`)
  - MCP SSE: `GET /mcp-sse/sse` & `POST /mcp-sse/messages/`

The template requests in [`test_main.http`](./test_main.http) can be run from
the IDE HTTP client against a running server.

## Development

```bash
uv run pytest tests/unit         # run isolated unit tests (no external DB/LLM required)
uv run pytest                    # run full suite (integration tests auto-skip when Neo4j is offline)
uv run ruff check .              # lint
uv run ruff format --check .     # verify formatting
uv run ruff format .             # auto-format
```

### Continuous Integration (GitHub Actions)

[`.github/workflows/ci.yml`](./.github/workflows/ci.yml) runs on `ubuntu-latest` (Linux only) for every **pull request** and **push** targeting `dev` (staging) or `main` (release):

1. Installs all dependency groups reproducibly with `uv sync --locked --all-groups` (Python `3.14`).
2. Runs `uv run ruff check .` and `uv run ruff format --check .`.
3. Runs `uv run pytest tests/unit -v`.

## Documentation site

The full product documentation is published online at
<https://gosmart.health/docs/gosmart-dictionary-service>.

To build or preview it locally, the docs tooling lives in the `docs` dependency
group (kept out of runtime deps). Run from `docs/zensical/`:

```bash
uv run --group docs zensical serve                    # live preview
uv run --group docs zensical build --strict --clean   # production build into ./site/
```

See [`docs/zensical/README.md`](./docs/zensical/README.md).

## License

Copyright (c) 2026, GoSmart Health — Apache-2.0
License. <https://gosmart.health>
