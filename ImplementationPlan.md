# Implementation Plan: Static Legal Pages (Terms of Use & Privacy Policy), Footer Links, and Signup Terms Reference

## Goal

Add public Terms of Use and Privacy Policy pages to the GoSmart Dictionary Service web portal (`src/gosmart_dictionary_service/web/`), expose them alongside an **Apache 2.0 License** link in the global footer (`base.html`), and update the signup page (`/register`) to explicitly reference and link to the Terms of Use (and Privacy Policy).

---

## Identified Gaps & Decisions Needed Before Implementation

Please review and confirm your preference on the following gaps before implementation begins:

1. **Directory Path & Rendering Model (`src/web` vs. `src/gosmart_dictionary_service/web`)**:
   - The repository serves its web portal from `src/gosmart_dictionary_service/web/` (there is no top-level `src/web/` directory).
   - **Recommended**: Serve static legal content via Jinja2 templates (`templates/terms_of_use.html` and `templates/privacy_policy.html` extending `base.html`) at clean public routes `GET /terms-of-use` and `GET /privacy-policy`. This keeps the shared topbar, light/dark mode toggle, and footer intact without requiring login or database queries.
   - *Alternative*: Serve raw standalone HTML files under `src/gosmart_dictionary_service/web/static/` (e.g. `/static/terms-of-use.html`, `/static/privacy-policy.html`), which would not inherit the shared layout/navigation.

2. **Privacy Policy PHI / HIPAA Clause vs. "Not for Clinical Use" Demo**:
   - The source page `https://gosmart.health/privacy-policy/` Section 3 (*Protected Health Information (PHI)*) states: *"For any patient data processed through our integrations, we adhere strictly to the Health Insurance Portability and Accountability Act (HIPAA) rules, utilizing end-to-end encryption and logging protocols."*
   - **Gap**: Because `https://ds.gosmart.health` is a **non-clinical technical demo** whose search/chat inputs may be sent to external LLM/embedding providers (e.g., Google AI Studio / Gemini) and whose registration emails are sent via Brevo, leaving Section 3 verbatim could mislead users into thinking this demo accepts PHI under HIPAA.
   - **Recommended**: Adapt Section 3 to state explicitly that **users must NOT submit Protected Health Information (PHI) or real patient data** to `https://ds.gosmart.health`, while retaining GoSmart Health's general HIPAA statement for separate contracted enterprise integrations. Also add brief disclosures for strictly necessary cookies (`gosmart_ds_session`, `gosmart_ds_csrf`, theme `localStorage`), Brevo verification emails, and third-party AI inference/embedding APIs.

3. **Missing Contact Section on Privacy Policy**:
   - `https://gosmart.health/privacy-policy/` omits a Contact Us section, whereas `https://gosmart.health/terms-of-use/` lists `compliance@gosmart.health`.
   - **Recommended**: Include a **Contact Us** section on Privacy Policy referencing `compliance@gosmart.health` (including for account/data deletion requests).

4. **Third-Party Clinical & DICOM Terminology Licensing Attribution**:
   - Existing `register.html` already states: *"I accept the GoSmart Health Dictionary Service terms of use and standard clinical/DICOM terminology attribution requirements."*
   - **Gap**: `https://gosmart.health/terms-of-use/` does not mention clinical/imaging vocabulary licenses (SNOMED CT / SNOMED International, LOINC / Regenstrief Institute, ICD-10-CM, UCUM, OHDSI Athena, DICOM / NEMA).
   - **Recommended**: Add a concise **Third-Party Terminology & Standards Attribution** subsection in Terms of Use so the signup checkbox and Terms document stay legally consistent, and clarify that self-hosting the Apache 2.0 software requires complying with the respective upstream vocabulary licenses.

5. **Signup Screen Reference to Privacy Policy & Demo Disclaimer**:
   - **Recommended**: In `register.html`, link directly to `/terms-of-use` (opening in a new tab so typed form fields aren't lost) and also link to `/privacy-policy`, while reiterating *"technical demonstration for software design and development — not for clinical use"* in the signup verbiage.

6. **Optional Future Consideration (Out of Scope unless Requested)**:
   - `:User` currently records `terms_accepted_at` (UTC timestamp) without a `terms_version` field. No schema change is proposed unless versioned legal acceptance tracking is desired.

---

## Proposed Changes

### 1. New Legal Content Templates (`src/gosmart_dictionary_service/web/templates/`)

- **Create [`src/gosmart_dictionary_service/web/templates/terms_of_use.html`](./src/gosmart_dictionary_service/web/templates/terms_of_use.html)** (extends `base.html`, `active_page = "terms"`):
  - **Last Updated** date (`December 04, 2026` or current date).
  - **Prominent Callout Banner** (`.alert-warn` / `.legal-callout`): Emphasizes that `https://ds.gosmart.health` is a **technical demonstration of open-source software** intended solely to aid in **software design and development**, is **not for clinical use**, and **must not be used for patient care or PHI**.
  - **1. Agreement to Terms**: Based on `https://gosmart.health/terms-of-use/`, scoped to `https://ds.gosmart.health` and the GoSmart Health Dictionary Service.
  - **2. Technical Demonstration & Open-Source Software**: Emphasizes that the hosted service showcases open-source software under the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) to aid developers and architects in software design, evaluation, and development, provided "as-is" without SLA or availability warranty.
  - **3. Not for Clinical Use & Medical Disclaimer**: Verbatim medical disclaimer from `https://gosmart.health/terms-of-use/`, strengthened to explicitly prohibit clinical diagnosis, treatment, or clinical decision-making, and prohibit submission of Protected Health Information (PHI).
  - **4. Prohibited Uses — No Resale, Proxying, or API Redistribution**: Explicitly prohibits reselling, sublicensing, or commercially redistributing content served from `https://ds.gosmart.health`—including by means of proxying, wrapping, scraping, or forwarding its REST API, MCP endpoints, or web portal. Clarifies that rate limits/quotas apply and violations may lead to API key revocation or account suspension, while users remain free to self-host the open-source codebase under Apache 2.0 using their own infrastructure and vocabulary licenses.
  - **5. Intellectual Property & Third-Party Terminology Attribution**: Base IP clause from `https://gosmart.health/terms-of-use/` (retaining Apache License 2.0 carve-out) plus attribution/compliance note for third-party clinical and imaging vocabularies (SNOMED CT, LOINC, ICD-10-CM, UCUM, OHDSI Athena, DICOM).
  - **6. Limitation of Liability**: Verbatim from `https://gosmart.health/terms-of-use/`.
  - **7. Contact Us**: `compliance@gosmart.health`.

- **Create [`src/gosmart_dictionary_service/web/templates/privacy_policy.html`](./src/gosmart_dictionary_service/web/templates/privacy_policy.html)** (extends `base.html`, `active_page = "privacy"`):
  - **Last Updated** date.
  - **1. Information We Collect**: Base verbiage from `https://gosmart.health/privacy-policy/` plus service specifics (registration email, display name, hashed password, API key metadata, request/quota logs, strictly necessary session/CSRF cookies, and local theme preference).
  - **2. Use of Information & Service Providers**: Base verbiage (*"We do not sell or lease your personal information to third parties"*) plus disclosure of Brevo (email verification) and configured AI inference/embedding providers (e.g., Google AI Studio / Gemini) for search and AI chat queries.
  - **3. Protected Health Information (PHI)**: Explicit notice **not to submit PHI or patient-identifiable data** to `https://ds.gosmart.health` (as a non-clinical technical demo), alongside GoSmart Health's general HIPAA statement from `https://gosmart.health/privacy-policy/` for contracted clinical integrations.
  - **4. Security Safeguards**: Verbatim from `https://gosmart.health/privacy-policy/`.
  - **5. Policy Updates**: Verbatim from `https://gosmart.health/privacy-policy/`.
  - **6. Contact Us**: `compliance@gosmart.health`.

### 2. Web Router (`src/gosmart_dictionary_service/web/router.py`)

- Add two public `GET` routes (accessible without login, accepting optional `current_user = Depends(get_optional_user)`):
  - `GET /terms-of-use` -> renders `terms_of_use.html` (`active_page="terms"`).
  - `GET /privacy-policy` -> renders `privacy_policy.html` (`active_page="privacy"`).
- (Optional convenience) Support `/terms` and `/privacy` as 301/308 redirects or aliases to `/terms-of-use` and `/privacy-policy` if desired.

### 3. Global Footer (`src/gosmart_dictionary_service/web/templates/base.html`)

- Update `<footer class="footer">` to display:
  - `{{ app_name }} v{{ app_version }} · GoSmart Health Terminology & Ontology Dictionary Service`
  - Links:
    - `Documentation` (`https://gosmart.health/docs/gosmart-dictionary-service/`, `target="_blank" rel="noopener noreferrer"`)
    - `Terms of Use` (`/terms-of-use`)
    - `Privacy Policy` (`/privacy-policy`)
    - `Apache 2.0 License` (`https://www.apache.org/licenses/LICENSE-2.0`, `target="_blank" rel="noopener noreferrer"`)

### 4. Signup Screen (`src/gosmart_dictionary_service/web/templates/register.html`)

- Update registration intro/subtitle and checkbox verbiage to:
  - Clearly state the hosted site is a **technical demonstration of open-source software** for design and development — **not for clinical use**.
  - Link directly to `<a href="/terms-of-use" target="_blank" rel="noopener noreferrer">Terms of Use</a>` and `<a href="/privacy-policy" target="_blank" rel="noopener noreferrer">Privacy Policy</a>` inside the required `terms_accepted` checkbox label.

### 5. Styling (`src/gosmart_dictionary_service/web/static/style.css`)

- Add clean, light/dark-compatible styles for `.legal-doc` (headings, lists, section spacing, emphasis callout box) and responsive `.footer` link layout (wrapping gracefully on small screens).

### 6. Documentation & Unit Tests

- **Documentation (`AGENTS.md` §1)**:
  - Update [`README.md`](./README.md) Web Portal routes list to include `/terms-of-use` and `/privacy-policy`.
- **Unit Tests (`tests/unit/test_web_portal.py`)**:
  - Test `GET /terms-of-use` returns `200 OK` without authentication and contains key terms (technical demo of open-source software, software design and development, not for clinical use, no resale/proxying/API redistribution of `https://ds.gosmart.health`, Apache 2.0 link, `compliance@gosmart.health`).
  - Test `GET /privacy-policy` returns `200 OK` without authentication and contains core privacy sections and non-PHI notice.
  - Test global footer on public pages contains `/terms-of-use`, `/privacy-policy`, and `Apache 2.0 License` linking to `https://www.apache.org/licenses/LICENSE-2.0`.
  - Test `GET /register` links to `/terms-of-use` (and `/privacy-policy`) in the signup UI verbiage, and `POST /register` without `terms_accepted` returns `400`.

---

## Verification Plan

1. **Ruff Lint & Format Gate (`AGENTS.md` §2)**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   ```
2. **Unit Tests**:
   ```bash
   uv run pytest tests/unit/test_web_portal.py
   ```
3. **Full Unit Suite Regression Check**:
   ```bash
   uv run pytest tests/unit/
   ```
