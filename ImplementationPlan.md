# Implementation Plan: GitHub Actions CI for Ruff & Isolated Unit Tests

## Goal

Configure a Linux-only GitHub Actions CI workflow that automatically enforces Ruff code quality checks and runs the isolated unit test suite (`tests/unit`) whenever a Pull Request targets `dev` (developer integration) or `main` (release manager merge).

---

## Phase 1 Audit Results (`tests/unit`)

All **18 test modules** (**173 tests**) under [`tests/unit/`](./tests/unit) were audited and executed locally with all IPv4/IPv6 network connections (`socket.socket.connect`) blocked:

- **Result**: `173 passed in 10.22s` with network sockets disabled (`uv run ruff check .` and `uv run ruff format --check .` also pass).
- **External Resources**:
  - **Neo4j**: Fully mocked/stubbed (`_MockNeo4jClient`, `_FakeNeo4jClient`, `InMemoryUserService`, `MagicMock`/`AsyncMock`, and patched `Neo4jClient.connect` / `verify_connectivity` / `close` in [`tests/conftest.py`](./tests/conftest.py)).
  - **LLMs (Ollama / Vertex AI / Google AI / Genkit)**: Fully stubbed via injected `synthesize_fn`, `generate_fn`, and `embed_fn` callbacks; `test_embedding_service_genkit_client_builds_and_caches_providers` only constructs in-memory `Genkit` client objects without network calls.
  - **Email (Brevo HTTP API)**: Tested via `httpx.MockTransport` and `DEV_MODE=True` local fallback (`tests/unit/test_auth_and_email.py`).
  - **Environment / Filesystem**: Tests use `make_test_settings()` (`_env_file=None`) and temporary directories (`tmp_path`, `tempfile.TemporaryDirectory`); `nlu_models/intent_models.zip` and `training/` are tracked in git; `gosmart-clinical-nlu` is publicly accessible (HTTP 200).
  - **Optional Local Seed Data**: `test_real_dicom_seed_files_validate_and_convert_cleanly` in [`tests/unit/test_dicom_models.py`](./tests/unit/test_dicom_models.py) is guarded by `@pytest.mark.skipif(not DATA_SOURCE_DICOM_DIR.exists(), ...)`, so on a clean CI checkout (`./data-source/dicom` absent) it skips cleanly (`172 passed, 1 skipped`).

---

## Phase 2 Proposed Workflow Design (`.github/workflows/ci.yml`)

### Workflow Specification

1. **Triggers (`on`)**:
   - `pull_request` targeting `branches: [dev, main]`
   - *(Optional alternative)* Add `workflow_dispatch` for manual re-runs or `push` on `[dev, main]` if post-merge verification is desired.
2. **Runner & Target Platform**:
   - `runs-on: ubuntu-latest` **only** (no macOS or Windows matrix targets).
3. **Concurrency**:
   - Group by `${{ github.workflow }}-${{ github.ref }}` with `cancel-in-progress: true` so new commits pushed to a PR cancel stale runs.
4. **Permissions**:
   - Minimal read-only token (`permissions: contents: read`).
5. **Steps**:
   1. `actions/checkout@v4`
   2. `astral-sh/setup-uv@v5` with `enable-cache: true` and `python-version-file: .python-version` (Python `3.14`)
   3. `uv sync --locked --group dev` (installs runtime + `dev` tools `ruff` and `pytest` reproducibly from `uv.lock`; omits `docs` group `zensical` for faster CI)
   4. `uv run ruff check .`
   5. `uv run ruff format --check .` *(recommended per `AGENTS.md` linting gate)*
   6. `uv run pytest tests/unit -v`

### Alternatives & Open Questions for Approval

1. **Formatting Check**: Include `uv run ruff format --check .` alongside `uv run ruff check .`? *(Recommended — matches `AGENTS.md`.)*
2. **Triggers**: Keep strictly `pull_request` to `[dev, main]`, or also include `workflow_dispatch` / `push` to `[dev, main]`?
3. **Dependency Sync**: Use `uv sync --locked --group dev` (faster, only lint + unit test deps) or `uv sync --locked --all-groups`?
4. **Documentation**: Also mention the CI workflow in [`README.md`](./README.md), or keep changes strictly to `.github/workflows/ci.yml`?

---

## Implementation Steps (After Approval)

1. Create `.github/workflows/ci.yml` with the approved configuration.
2. Optionally update [`README.md`](./README.md) Development section if approved.
3. Verify locally:
   - `uv run ruff check .`
   - `uv run ruff format --check .`
   - `uv run pytest tests/unit -v`
4. Note: `dev` branch does not exist on `origin` yet; create `dev` from `main` when ready for developer PRs.
