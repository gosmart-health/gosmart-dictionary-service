# Implementation Plan: Migrate Neo4j Full-Text & Vector Index Queries to Cypher 25 `SEARCH`

## Goal

Eliminate Neo4j Cypher 25 deprecation warnings (`gql_status='01N01'`: `db.index.fulltext.queryNodes is deprecated. It is replaced by SEARCH.`) by migrating all full-text and vector index queries in `SearchService` to native Cypher 25 `SEARCH` clauses. Because this is a new service with no external backward-compatibility requirement, all queries will target Cypher 25 directly (Neo4j `2026.09+`) with no legacy Cypher 5 fallback paths.

---

## Root Cause & Audit Findings

- **Neo4j Cypher 25 Deprecations:**
  - `db.index.vector.queryNodes()` was deprecated in Cypher 25 as of **Neo4j 2026.04**.
  - `db.index.fulltext.queryNodes()` was deprecated in Cypher 25 as of **Neo4j 2026.10** (full-text `SEARCH` was introduced in **Neo4j 2026.09**).
- **Affected Queries in [`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py):**
  1. `_CONCEPT_FULLTEXT_CYPHER` (`concept_fulltext_idx`)
  2. `_DICOM_ELEMENT_FULLTEXT_CYPHER` (`dicom_element_fulltext_idx`)
  3. `_DICOM_STRUCTURE_FULLTEXT_CYPHER` (`dicom_structure_fulltext_idx`)
  4. `_DICOM_VECTOR_SEARCH_CYPHER` (`embedding_vector_idx`)
- **Post-Filtering Caveat (`FULLTEXT INDEX`):**
  - Cypher 25 `SEARCH ... IN (FULLTEXT INDEX ... LIMIT $index_limit)` requires a non-null `LIMIT` (`0 <= top_k <= 2147483647`) and does **not** support an in-index `WHERE` subclause.
  - Any `WHERE` predicates (`$test_id`, `$vocabs`, `$domains`, `$valid_only`, `$standard_only`, `$labels`) execute as post-filters after the index returns `top_k` hits.
  - Therefore, `$index_limit` must over-fetch relative to the final `$candidate_limit` / `$limit` so restrictive filters (especially vocabulary/domain filters and `test_id`-isolated integration tests running alongside production concepts) are not starved.

---

## Proposed Design & Code Changes

### 1. Cypher 25 `SEARCH` Query Migration ([`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py))

1. **`_CONCEPT_FULLTEXT_CYPHER`**:
   ```cypher
   MATCH (c:Concept)
   SEARCH c IN (
       FULLTEXT INDEX concept_fulltext_idx
       FOR $lucene_query
       LIMIT $index_limit
   ) SCORE AS score
   WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
     AND ($vocabs IS NULL OR c.vocabulary_id IN $vocabs)
     AND ($domains IS NULL OR c.domain_id IN $domains)
     AND (NOT $valid_only OR c.invalid_reason IS NULL)
     AND (NOT $standard_only OR c.standard_concept = 'S')
   RETURN ...
   ORDER BY lexical_score DESC
   LIMIT $candidate_limit
   ```

2. **`_DICOM_ELEMENT_FULLTEXT_CYPHER`**:
   ```cypher
   MATCH (e:DicomElement)
   SEARCH e IN (
       FULLTEXT INDEX dicom_element_fulltext_idx
       FOR $lucene_query
       LIMIT $index_limit
   ) SCORE AS score
   WHERE (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
     AND (NOT $valid_only OR coalesce(e.is_retired, false) = false)
   RETURN ...
   ORDER BY lexical_score DESC
   LIMIT $limit
   ```

3. **`_DICOM_STRUCTURE_FULLTEXT_CYPHER`**:
   ```cypher
   MATCH (n)
   SEARCH n IN (
       FULLTEXT INDEX dicom_structure_fulltext_idx
       FOR $lucene_query
       LIMIT $index_limit
   ) SCORE AS score
   WHERE (($test_id IS NULL AND n.test_id IS NULL) OR ($test_id IS NOT NULL AND n.test_id = $test_id))
     AND any(lbl IN labels(n) WHERE lbl IN $labels)
   RETURN ...
   ORDER BY lexical_score DESC
   LIMIT $limit
   ```

4. **`_DICOM_VECTOR_SEARCH_CYPHER`**:
   ```cypher
   MATCH (emb:Embedding)
   SEARCH emb IN (
       VECTOR INDEX embedding_vector_idx
       FOR $query_vec
       LIMIT $fetch_k
   ) SCORE AS score
   WHERE (($test_id IS NULL AND emb.test_id IS NULL) OR ($test_id IS NOT NULL AND emb.test_id = $test_id))
     AND emb.modelTag = $model_tag
   MATCH (emb)-[:EMBEDS]->(n)
   WHERE ...
   WITH n, max(score) AS vector_score
   RETURN ...
   ORDER BY vector_score DESC
   LIMIT $limit
   ```

### 2. Over-Fetch Sizing Helper (`_compute_fulltext_index_limit`)

Add a pure helper in [`src/gosmart_dictionary_service/service/search_service.py`](./src/gosmart_dictionary_service/service/search_service.py) to calculate `$index_limit` in a single database round-trip without starving post-filters:

- **Unfiltered clinical / DICOM full-text:** `max(target_limit * 5, 250)`
- **Filtered (e.g., `vocabs`, `domains`, `standard_only`, or subset of DICOM structure labels):** `max(target_limit * 25, 2500)`
- **`test_id`-isolated queries (coexisting with full production graphs):** `max(target_limit * 50, 20000)`
- Bounded by a safe hard cap (e.g., `100_000`) so `LIMIT` always remains a valid non-negative 32-bit integer.

### 3. Tests

- **Unit Tests ([`tests/unit/test_search_service.py`](./tests/unit/test_search_service.py)):**
  - Verify all 4 index Cypher constants use Cypher 25 `SEARCH ... IN (FULLTEXT INDEX ...)` / `SEARCH ... IN (VECTOR INDEX ...)` and contain no deprecated `CALL db.index.` calls.
  - Verify `_compute_fulltext_index_limit` scales appropriately across unfiltered, filtered (`vocabs`, `domains`, `standard_only`), and `test_id`-scoped searches, and never exceeds the upper cap.
  - Verify `SearchService._search_clinical` and `SearchService._search_dicom` pass `index_limit` in query parameters.
- **Integration Tests ([`tests/integration/test_search_service_neo4j.py`](./tests/integration/test_search_service_neo4j.py)):**
  - Add a full-text search assertion inside `test_search_service_isolated_graph_operations` (against `test_id`-isolated synthetic concepts) to verify post-filter recall alongside production data.
  - Capture `neo4j.notifications` logs during live full-text searches and assert no `DEPRECATION` (`01N01`) warnings are emitted.

### 4. Documentation Updates (`AGENTS.md` §1)

- Update [`docs/design_notes/architecture.md`](./docs/design_notes/architecture.md) and [`docs/zensical/docs/architecture.md`](./docs/zensical/docs/architecture.md) to reflect native Cypher 25 `SEARCH` for both full-text and vector indexes (removing the outdated Cypher 5 `CALL db.index.vector.queryNodes(...)` fallback note).
- Note the Neo4j `2026.09+` / Cypher 25 requirement in [`README.md`](./README.md).

---

## Verification Steps (After Approval)

1. `uv run ruff check .`
2. `uv run ruff format --check .`
3. `uv run pytest tests/unit -v`
4. `uv run pytest tests/integration/test_search_service_neo4j.py -v` (verifies live Cypher 25 `SEARCH` execution with zero deprecation warnings when Neo4j is reachable)
