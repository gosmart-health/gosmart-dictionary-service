# Implementation Plan: Use `parent` and `child` Labels in the Ontology Hierarchy List (`/explore`)

## Problem & Analysis

In [`explore.html`](./src/gosmart_dictionary_service/web/templates/explore.html) (`L275-L278`), each row in the **Ontology Hierarchy** table renders the relationship predicate (`Is a`) with `row.direction` underneath:

```html
<span class="mono" style="font-weight:600;">{{ row.predicate }}</span>
<div class="muted" style="font-size:0.75rem;">{{ row.direction }}</div>
```

Previously, [`_format_related_row`](./src/gosmart_dictionary_service/web/router.py#L452-L512) set `"direction": rel.direction.value`, which displayed `"forward"` and `"reverse"` from the graph traversal enum [`RelationDirection`](./src/gosmart_dictionary_service/model/search.py).

- In Neo4j, every `:IS_A` edge is strictly stored as `(child)-[:IS_A {relationship_id: "Is a"}]->(parent)` (`Subsumes` is deduplicated during ingestion in [`constants.py`](./src/gosmart_dictionary_service/model/clinical/constants.py#L51)).
- [`_map_rel_type_to_reason`](./src/gosmart_dictionary_service/service/search_service.py#L859-L868) maps `:IS_A` edges unambiguously:
  - `RelationDirection.FORWARD` `(seed)-[:IS_A]->(dst)` → `MatchSource.IS_A_PARENT` (**parent** / supertype)
  - `RelationDirection.REVERSE` `(src)-[:IS_A]->(seed)` → `MatchSource.IS_A_CHILD` (**child** / subtype)
- Showing `"forward"` / `"reverse"` beneath `"Is a"` forces users to mentally decode Neo4j edge orientation, whereas `"parent"` / `"child"` immediately conveys taxonomic hierarchy.

---

## Confirmed Design Decisions

1. **Row Direction Label Casing**: Lowercase `"parent"` and `"child"` to match the muted lowercase styling of `"forward"` / `"reverse"` / `"both"` used in the other Explorer tables.
2. **Ontology Hierarchy Section Heading & Subtitle (`web/router.py`)**: Update to `"Ontology Hierarchy (IS_A Parents & Children)"` / `"Direct parent (supertype) and child (subtype) concepts in the terminology graph."` for consistency with the row labels.
3. **API & Non-Hierarchical Table Scope (No Breaking Changes)**: Apply `"parent"` / `"child"` **only** to Ontology Hierarchy rows (`MatchSource.IS_A_PARENT` / `MatchSource.IS_A_CHILD`) in the web portal presentation layer (`web/router.py`). Keep `RelationDirection` (`forward` / `reverse` / `both`) unchanged in `model/search.py`, REST API (`/api/v1/search/related`), MCP tools, and non-hierarchical Explorer tables (Crosswalks, Defining Attributes, DICOM Links).

---

## Proposed Changes

### 1. Web Router ([`src/gosmart_dictionary_service/web/router.py`](./src/gosmart_dictionary_service/web/router.py))

- Add helper `_format_relation_direction_label(rel: RelatedConceptHit) -> str` (used in `_format_related_row`):
  - `MatchSource.IS_A_PARENT` → `"parent"`
  - `MatchSource.IS_A_CHILD` → `"child"`
  - All other `MatchSource` values → `rel.direction.value` (unchanged: `"forward"`, `"reverse"`, `"both"`).
- In `_group_neighborhood_tables`, update the Ontology Hierarchy group title and subtitle to `"Ontology Hierarchy (IS_A Parents & Children)"` and `"Direct parent (supertype) and child (subtype) concepts in the terminology graph."`.

### 2. Unit Tests ([`tests/unit/test_web_portal.py`](./tests/unit/test_web_portal.py))

- Add a modular unit test covering `/explore` Ontology Hierarchy rendering with both `MatchSource.IS_A_PARENT` (`RelationDirection.FORWARD`) and `MatchSource.IS_A_CHILD` (`RelationDirection.REVERSE`) relationships alongside a non-hierarchical crosswalk (`MatchSource.MAPS_TO`):
  - Verify the Ontology Hierarchy table renders `"Ontology Hierarchy (IS_A Parents & Children)"`, displays `"parent"` for `IS_A_PARENT` and `"child"` for `IS_A_CHILD`, and does **not** display `"forward"` or `"reverse"` in hierarchy rows.
  - Verify non-hierarchical tables (e.g., Crosswalks `MAPS_TO`) continue to display `rel.direction.value` (`"forward"` / `"reverse"`).

### 3. Documentation Check (`AGENTS.md` §1)

- No CLI options, environment variables, configuration settings, REST API parameters, or MCP schemas change; no `README.md` or `./docs` updates are required.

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
