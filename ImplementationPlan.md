# Implementation Plan: Widen AI Chat Layout (`chat.html`) to Expand Across the Viewport

## Problem & Root Cause Analysis

On desktop viewports, [`chat.html`](./src/gosmart_dictionary_service/web/templates/chat.html) leaves large unused horizontal margins and forces horizontal scrolling inside the grounded results table panel (`.citation-table`), resulting in a worse experience than [`explore.html`](./src/gosmart_dictionary_service/web/templates/explore.html).

Inspecting [`base.html`](./src/gosmart_dictionary_service/web/templates/base.html) and [`style.css`](./src/gosmart_dictionary_service/web/static/style.css) reveals two compounding causes:

1. **Fixed `max-width: 1040px` on the shared layout container**:
   - `.container` (`style.css:211-217`) is capped at a fixed `max-width: 1040px`.
   - `chat.html` does not override `{% block container_class %}` from `base.html`, so on standard desktop/laptop viewports (1440px–2560px) large empty margins remain on both sides.
2. **Extra nested horizontal padding/borders inside `chat.html` (~100px narrower than `explore.html`)**:
   - In `explore.html`, `<div class="table-wrap"><table class="citation-table">` sits directly inside `<section class="card">`, leaving **~950px** of usable table width (`1040 - 40 (.container) - 48 (.card) - 2 (border)`).
   - In `chat.html`, the same 6-column `.citation-table` (with 3 action buttons: `Drill Down`, `Ask in Chat`, `Copy Macro`, monospace identifiers, and inline related chips) is nested inside **four padded/bordered containers**:
     - `.container` (`-40px`) → `.card` (`-50px`) → `.chat-log` (`-34px`, plus ~`15px` vertical scrollbar) → `.chat-msg-assistant` (`-34px`) → `.citation-drawer` (`-2px`).
   - Usable table width in `chat.html` drops to **~850px**, forcing `.table-wrap { overflow-x: auto; }` to show an internal horizontal scrollbar.

---

## Confirmed Design Decisions

1. **Maximum Width Cap**: Cap `.container-wide` at `max-width: 1680px` (reusing `.container`'s `width: 100%; padding: 0 1.25rem;`). Expands to ~97% of 1280px–1728px viewports (giving ~1215px–1500px of usable table width — eliminating horizontal table scrolling on desktop) while preventing overly long prose lines on ultrawide displays.
2. **Topbar & Footer**: Keep `.topbar-inner` and `.footer-inner` **as-is** at `max-width: 1040px` (no changes to `base.html`), so navigation remains stationary across pages while the `/chat` workspace expands below.
3. **Page Scope**: Apply `.container-wide` to **`chat.html` only**, preserving `explore.html` and all other portal pages unchanged.
4. **Chat Ergonomics**: Update `.chat-log` `max-height` to `clamp(420px, 65vh, 820px)`, bound `.chat-msg-user` to `max-width: min(75%, 72ch)` on wide viewports, keep `.chat-msg-assistant` at full `100%` width, and retain `.table-wrap { overflow-x: auto; }` with tighter compact-screen padding on `@media (max-width: 768px)`.

---

## Proposed Changes

### 1. AI Chat Template ([`src/gosmart_dictionary_service/web/templates/chat.html`](./src/gosmart_dictionary_service/web/templates/chat.html))

- Set `{% block container_class %}container-wide{% endblock %}` (using the existing hook on `<main class="container {% block container_class %}{% endblock %}">` in `base.html`).
- No changes to `base.html`, the chat form, citation drawer markup, or `portal.js`.

### 2. Stylesheet ([`src/gosmart_dictionary_service/web/static/style.css`](./src/gosmart_dictionary_service/web/static/style.css))

- Add `.container-wide { max-width: 1680px; }` right alongside `.container` and `.container-narrow`.
- Keep `.topbar-inner` and `.footer-inner` unchanged at `max-width: 1040px`.
- Polish wide-screen chat ergonomics:
  - Keep `.chat-msg-assistant` at `align-self: stretch; max-width: 100%;` so assistant text (including any markdown/ASCII tables) and `.citation-drawer` tables span the full widened card.
  - Bound `.chat-msg-user` with `max-width: min(75%, 72ch);` so short user prompt bubbles remain well-proportioned on wide monitors instead of stretching across the viewport.
  - Update `.chat-log` `max-height` from `620px` to `clamp(420px, 65vh, 820px)`.
  - Keep `.table-wrap { overflow-x: auto; }` as a responsive fallback for narrow/mobile viewports, and add a small `@media (max-width: 768px)` rule reducing nested horizontal padding in `.container-wide`, `.card`, `.chat-log`, and `.chat-msg` on compact screens.

### 3. Unit Tests ([`tests/unit/test_web_portal.py`](./tests/unit/test_web_portal.py))

- Add a modular unit test verifying:
  - `GET /chat` renders `<main class="container container-wide">` (using `container-wide`).
  - `GET /explore` (standard `container`) and `GET /login` (`container-narrow`) do **not** include `container-wide`.
  - `GET /static/style.css` defines `.container-wide` with `max-width: 1680px` while `.topbar-inner` and `.footer-inner` remain at `max-width: 1040px`.

### 4. Documentation Check (`AGENTS.md` §1)

- No CLI options, environment variables, configuration settings, or MCP capabilities change; no `README.md` or `./docs` usage updates are required.

---

## Verification Plan

1. **Ruff Lint & Format Gate (`AGENTS.md` §2)**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   ```
2. **Web Portal Unit Tests**:
   ```bash
   uv run pytest tests/unit/test_web_portal.py
   ```
3. **Full Unit Suite Regression Check**:
   ```bash
   uv run pytest tests/unit/
   ```
4. **IDE Code Analysis**:
   - Run PyCharm `lint_files` (`min_severity=strong_warning`) on all modified source files.
5. **Manual Visual Check** (recommended on local server):
   - Open `/chat` at 1280px, 1440px, 1920px, and mobile (~390px) widths, run a query returning a 6-column grounded table, and confirm:
     - No horizontal scrolling inside `.citation-table-wrap` on desktop viewports.
     - Top bar and footer stay centered at `1040px` consistently with other pages.
     - `/explore`, `/keys`, `/login`, and `/` layouts remain unaffected.
