 Demonstration Usage Rate Limiter# Walkthrough: 5-Hour Search & AI Chat Quota 
 (`GOSMART_DS_LIMIT_PER_5H`)

> [!NOTE]
> Free (`PUBLIC`) registrant accounts now enforce a configurable 5-hour (`18,000s`) demonstration usage quota on LLM- and embedding-invoking search and AI chat queries (`GOSMART_DS_LIMIT_PER_5H`, default `100`), while keeping account/API-key management, deterministic code/tag lookups, entity drill-downs, local `stdio` MCP sessions, and `PAID` / `ADMIN` / `INTERNAL_SERVICE` accounts unmetered.

---

## 1. Request Flow & Quota Architecture

```mermaid
flowchart TD
    Req["Incoming Request (Web / REST / Remote MCP)"] --> Auth["Auth & Session Resolution"]
    Auth --> Refill["ensure_quota_refilled_for_service()<br/>Refill if null/empty or now >= limit_reset_epoch"]
    Refill --> IsMetered{"Invokes LLM / Vector<br/>Search or AI Chat?"}
    IsMetered -- "No (Login, /keys, /me, Exact Code Lookup, Drill-Down, Ontology Traversal, stdio MCP)" --> AllowFree["Allow (0 Quota Consumed)"]
    IsMetered -- "Yes (POST /api/v1/chat, POST /chat, GET /explore?q=..., MCP search_dictionary / ask_dictionary_ai)" --> TierCheck{"Exempt Tier / Role?<br/>(PAID, ADMIN, INTERNAL_SERVICE)"}
    TierCheck -- "Yes" --> AllowPaid["Allow (is_unlimited = True)"]
    TierCheck -- "No (PUBLIC Free Tier)" --> Consume["Atomic Neo4j Cypher Refill + Decrement (-1)"]
    Consume --> CheckRem{"Remaining Balance<br/>Before Query > 0?"}
    CheckRem -- "Yes" --> Exec["Execute Search / Chat & Attach Quota Metadata + X-RateLimit-* Headers"]
    CheckRem -- "No (0 Left)" --> Block429["HTTP 429 + Retry-After + Local-Time Reset Banner / MCP QuotaExceededError"]
```

---

## 2. Completed Changes by Layer

### A. Configuration & Domain Models
- **[config.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/core/config.py#L22-L145)** & **[.env.example](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/.env.example#L73-L79)**
  - Added `QUOTA_WINDOW_SECONDS: int = 5 * 3600` (`18,000` seconds).
  - Added `Settings.LIMIT_PER_5H: int = Field(default=100, ge=0, ...)` mapped from `GOSMART_DS_LIMIT_PER_5H`.
- **[auth.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/model/auth.py#L22-L177)** & **[chat_service.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/service/chat_service.py#L101-L111)**
  - Added `limit_rate_per_5h: Optional[int]` (remaining query balance in the active 5-hour window) and `limit_reset_epoch: Optional[int]` (UTC Unix epoch timestamp in seconds when the window refills) to `UserNode` and `UserProfileResponse`.
  - Added `QuotaStatus` (`is_unlimited`, `limit_per_5h`, `limit_rate_per_5h`, `limit_reset_epoch`, `limit_reset_iso`, `window_seconds`) to `UserProfileResponse` and `ChatResponse`.

### B. Atomic Neo4j Refill, Decrement & Exemption Logic
- **[user_service.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/service/user_service.py)**
  - **Registration Initialization (`register_user`)**: Seeds `limit_rate_per_5h = settings.LIMIT_PER_5H` and `limit_reset_epoch = now_epoch + 18000` on newly created `:User` nodes.
  - **Tier & Role Exemption (`is_user_exempt_from_quota`, `resolve_user_quota_allowance_5h`)**: Exempts `tier` in `{"PAID", "INTERNAL_SERVICE", "ADMIN"}` or `system_roles` intersecting `{"ADMIN", "PLATFORM_ADMIN"}` (`is_unlimited = True`), while keeping `resolve_user_quota_allowance_5h` extensible for future paid tier allowances.
  - **Refill Check (`ensure_user_quota_refilled`, `ensure_quota_refilled_for_service`)**: Automatically resets and refills `:User.limit_rate_per_5h` and `:User.limit_reset_epoch` whenever either field is `None`/empty or `now_epoch >= limit_reset_epoch`.
  - **Atomic Consumption (`consume_search_quota`, `consume_quota_for_service`)**: Atomically refills expired/missing windows and decrements `u.limit_rate_per_5h` by `1` per metered user query in a single Neo4j Cypher `MATCH ... WITH ... SET ... RETURN` statement, raising `QuotaExceededError` when `pre_remaining <= 0`.
  - **Standardized `429` Contract (`QuotaExceededError`, `build_rate_limit_headers`)**: Produces structured JSON error payloads (`error: "quota_exceeded"`, `detail`, `limit_per_5h`, `limit_rate_per_5h: 0`, `limit_reset_epoch`, `limit_reset_iso`, `retry_after_seconds`) and HTTP headers (`Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`).
- **[auth_dependency.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/core/auth_dependency.py)** & **[endpoints/auth.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/api/v1/endpoints/auth.py)**
  - Evaluates `ensure_quota_refilled_for_service` upon login (`POST /api/v1/auth/login`) and on every authenticated JWT, cookie, or `X-API-Key` request, and includes live `quota` metadata in `/api/v1/auth/login` and `/api/v1/auth/me`.

### C. Metered vs. Unmetered Endpoints & MCP Tools
| Surface | Metered (`-1` Query per User Action) | Unmetered (`0` Queries — Refill Check Only) |
| :--- | :--- | :--- |
| **REST API** | `POST /api/v1/chat` ([endpoints/chat.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/api/v1/endpoints/chat.py)) | `/api/v1/health`, `/api/v1/auth/register`, `/verify-email`, `/login`, `/me`, `/api/v1/auth/keys*` |
| **Web Portal** | `POST /chat`, `GET /explore?q=...` when `q` is non-empty and not an entity lookup ([web/router.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/router.py)) | `/`, `/register`, `/verify-email`, `/login`, `/logout`, `/keys*`, empty `GET /explore`, drill-downs `GET /explore?id=...` or `?code=...` |
| **MCP Server** | Authenticated remote HTTP/SSE `search_dictionary` & `ask_dictionary_ai` ([mcp_service.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/service/mcp_service.py)) | Local CLI `stdio` MCP calls, plus `inspect_entity`, `lookup_concept`, `lookup_dicom`, `find_related_concepts`, `expand_descendants`, `crosswalk_codes`, `check_subsumption`, `manage_mcp_session` (reports `quota` on `action="status"`), `dictionary_health_check`, `*_llm_configuration` |

### D. Web Portal Feedback & Browser Local-Time Hydration
- **[base.html](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/templates/base.html)**: Added `#nav-quota-badge` displaying `X / Y queries left` (transitioning automatically across info, warning `<= 10`, and exhausted `0` visual states) or `Unlimited queries` for exempt tiers.
- **[chat.html](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/templates/chat.html)**, **[explore.html](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/templates/explore.html)**, & **[keys.html](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/templates/keys.html)**:
  - Added `#page-quota-bar` explaining the free-tier 5-hour demonstration quota expectation, remaining count, and unmetered deterministic lookups/API key operations.
  - Added `#quota-exceeded-banner` (`role="alert"`) with `<time data-local-epoch="...">` reset timestamps and UTC `<noscript>` fallback.
- **[portal.js](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/static/portal.js)** & **[style.css](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/src/gosmart_dictionary_service/web/static/style.css)**:
  - Added `formatEpochToLocalTime` and `hydrateAllLocalTimestamps` using `Intl.DateTimeFormat` with the visitor's browser clock and local timezone (`year`, `month`, `day`, `hour`, `minute`, `timeZoneName: "short"`), plus UTC ISO tooltips.
  - Updated `initChatForm()` to sync `#nav-quota-badge` and `#page-quota-remaining` live on `200 OK` responses and display `#quota-exceeded-banner` with the formatted local reset time on `HTTP 429`.
  - Added responsive light- and dark-mode styles for `.pill-quota`, `.pill-warn`, `.quota-info-bar`, and `.quota-exceeded-banner`.

### E. Documentation Updates
- Updated **[README.md](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/README.md)**, **[docs/zensical/docs/getting-started/index.md](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/docs/zensical/docs/getting-started/index.md)**, **[docs/design_notes/architecture.md](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/docs/design_notes/architecture.md)**, and **[docs/zensical/docs/architecture.md](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/docs/zensical/docs/architecture.md)** with `GOSMART_DS_LIMIT_PER_5H`, `:User` schema fields, metered vs. unmetered boundaries, and `HTTP 429` headers/local-time behavior.

---

## 3. Verification Summary

| Check | Target | Result |
| :--- | :--- | :--- |
| **Unit Tests** | `pytest tests/unit -v` ([test_auth_api.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/tests/unit/test_auth_api.py), [test_web_portal.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/tests/unit/test_web_portal.py), [test_mcp_service.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/tests/unit/test_mcp_service.py), + full suite) | `182 passed` |
| **Neo4j Integration** | `pytest tests/integration/test_auth_web_neo4j.py -v` ([test_auth_web_neo4j.py](file:///Users/manabutokunaga/development/dicom-fhir/gosmart-dictionary-service/tests/integration/test_auth_web_neo4j.py), pre-test-only `test_id` cleanup) | `1 passed` |
| **Ruff Lint & Format** | `uv run ruff check . && uv run ruff format --check .` | `All checks passed! 83 files already formatted` |
| **PyCharm Inspections** | `lint_files` across all 19 modified Python, HTML, CSS, and JS files | `0` errors, `0` introduced warnings |
