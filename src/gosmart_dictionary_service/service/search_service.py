"""Unified Clinical Terminology & DICOM Dictionary Search and Ontology Traversal Service."""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Any, Dict, List, LiteralString, Optional, Set, Tuple, TypeVar

from gosmart_dictionary_service.actor.pool import search_actor_runtime
from gosmart_dictionary_service.core.config import Settings, get_settings
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.embedding import EmbeddingTaskType
from gosmart_dictionary_service.model.llm_config import DEFAULT_EMBEDDING_CONFIG_TAG
from gosmart_dictionary_service.model.search import (
    DEFAULT_UNIFIED_ENTITY_TYPES,
    DICOM_ENTITY_TYPES,
    EntityNeighborhood,
    ExtractedCodeEntity,
    FHIRCoding,
    GraphEdgeView,
    GraphNodeView,
    MatchSource,
    NLUIntent,
    NLUParseResult,
    RelatedConceptHit,
    RelationDirection,
    SearchEntityType,
    SearchHit,
    SearchResponse,
    SubsumptionOutcome,
    build_drilldown_url,
    normalize_entity_types,
)
from gosmart_dictionary_service.service.embedding_service import EmbeddingService
from gosmart_dictionary_service.service.llm_config_service import LLMConfigService
from gosmart_dictionary_service.service.nlu_service import (
    ClinicalNLUService,
    NLUParserProtocol,
    StubNLUService,
)
from gosmart_dictionary_service.service.system_service import DEFAULT_GROUP_CODE, normalize_test_id

logger = get_logger("gosmart_ds.search")

_T = TypeVar("_T")

_ClinicalPhraseResult = Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]], Dict[str, int]]
_DicomPhraseResult = Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]]]
_PhraseBundle = Tuple[Optional[_ClinicalPhraseResult], Optional[_DicomPhraseResult]]


_DICOM_STRUCTURAL_LABELS: frozenset[str] = frozenset(
    {
        "DicomCIOD",
        "DicomModule",
        "DicomMacro",
        "DicomSOPClass",
        "DicomConfidentialityProfile",
    }
)

# Lucene reserved special characters and uppercase boolean operators requiring escaping/neutralization
_LUCENE_SPECIAL_RE = re.compile(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)')
_LUCENE_BOOLEAN_OPS: frozenset[str] = frozenset({"AND", "OR", "NOT"})
_ALPHA_NUM_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Maximum hub degree for 2-hop shared-attribute traversal (skips generic hubs like 'Point in time')
_MAX_SHARED_AXIS_DEGREE = 5000

# Probability discount & cap constants for hybrid discovery beneath deterministic code matches
_REWRITTEN_DISCOUNT_WITH_EXACT = 0.78
_REWRITTEN_CAP_WITH_EXACT = 0.85
_SYNTHESIZED_PHRASE_DISCOUNT = 0.68
_SYNTHESIZED_PHRASE_CAP = 0.78
_CONSENSUS_BOOST_PER_EXTRA_PHRASE = 0.03

# Priority weights for ordering aggregated related concepts
_RELATION_BASE_SCORE: Dict[MatchSource, float] = {
    MatchSource.REPLACED_BY: 1.00,
    MatchSource.MAPS_TO: 0.96,
    MatchSource.MAPPED_FROM: 0.92,
    MatchSource.IS_A_PARENT: 0.88,
    MatchSource.IS_A_CHILD: 0.84,
    MatchSource.HAS_ATTRIBUTE: 0.80,
    MatchSource.REPLACES: 0.76,
    MatchSource.SHARED_ATTRIBUTE: 0.74,
    MatchSource.USED_AS_ATTRIBUTE_BY: 0.68,
    MatchSource.SIBLING: 0.65,
    MatchSource.DICOM_RELATION: 0.82,
}

# -----------------------------------------------------------------------------
# Cypher Queries
# -----------------------------------------------------------------------------

_LOOKUP_CONCEPT_CYPHER: LiteralString = """
MATCH (c:Concept {vocabulary_id: $vocab, code: $code})
WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
OPTIONAL MATCH (c)-[:BELONGS_TO_SYSTEM]->(cs:CodeSystem)
RETURN c.id AS id,
       c.vocabulary_id AS vocabulary_id,
       c.code AS code,
       c.display AS display,
       coalesce(c.system_uri, cs.system_uri, '') AS system_uri,
       cs.version AS system_version,
       c.coding_macro AS coding_macro,
       c.domain_id AS domain_id,
       c.concept_class_id AS concept_class_id,
       c.standard_concept AS standard_concept,
       c.invalid_reason AS invalid_reason,
       coalesce(c.is_deprecated, c.invalid_reason IS NOT NULL) AS is_deprecated,
       c.athena_concept_id AS athena_concept_id,
       coalesce(c.synonyms, []) AS synonyms,
       c.definition AS definition
LIMIT 1
"""

_LOOKUP_DICOM_ELEMENT_CYPHER: LiteralString = """
MATCH (e:DicomElement)
WHERE (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
  AND (
      e.tag_hex = $tag_hex
      OR e.tag = $tag_formatted
      OR toLower(e.keyword) = toLower($raw)
  )
RETURN e.id AS id,
       'DicomElement' AS entity_type,
       e.tag AS tag,
       e.tag_hex AS tag_hex,
       e.keyword AS keyword,
       e.name AS name,
       e.vr AS vr,
       e.vm AS vm,
       coalesce(e.is_retired, false) AS is_retired,
       e.description AS description,
       coalesce(e.system_uri, 'http://gosmart.health/terminology/dicom-tag') AS system_uri,
       e.coding_macro AS coding_macro
LIMIT 1
"""

_LOOKUP_DICOM_SOP_CYPHER: LiteralString = """
MATCH (s:DicomSOPClass {sop_class_uid: $uid})
WHERE (($test_id IS NULL AND s.test_id IS NULL) OR ($test_id IS NOT NULL AND s.test_id = $test_id))
RETURN s.id AS id,
       'DicomSOPClass' AS entity_type,
       s.sop_class_uid AS code,
       s.name AS name,
       s.ciod_name AS ciod_name,
       coalesce(s.system_uri, 'http://gosmart.health/terminology/dicom-sop-class') AS system_uri
LIMIT 1
"""

_DICOM_ELEMENT_RELATED_CYPHER: LiteralString = """
MATCH (e:DicomElement {id: $node_id})
CALL (e) {
    MATCH (m:DicomModule)-[u:USES_ELEMENT]->(e)
    WHERE (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
    RETURN m.id AS id,
           'DicomModule' AS entity_type,
           'reverse' AS direction,
           'dicom_relation' AS relation_reason,
           'USES_ELEMENT' AS relationship_id,
           coalesce(m.module_id, m.id) AS code,
           m.name AS display,
           coalesce(m.system_uri, 'http://gosmart.health/terminology/dicom-module') AS system_uri,
           {requirement_type: u.requirement_type, path: u.path} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (mc:DicomMacro)-[u2:USES_ELEMENT]->(e)
    WHERE (($test_id IS NULL AND mc.test_id IS NULL) OR ($test_id IS NOT NULL AND mc.test_id = $test_id))
    RETURN mc.id AS id,
           'DicomMacro' AS entity_type,
           'reverse' AS direction,
           'dicom_relation' AS relation_reason,
           'USES_ELEMENT' AS relationship_id,
           coalesce(mc.macro_id, mc.id) AS code,
           mc.name AS display,
           coalesce(mc.system_uri, 'http://gosmart.health/terminology/dicom-macro') AS system_uri,
           {requirement_type: u2.requirement_type, path: u2.path} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (e)-[:HAS_CONFIDENTIALITY_PROFILE]->(cp:DicomConfidentialityProfile)
    WHERE (($test_id IS NULL AND cp.test_id IS NULL) OR ($test_id IS NOT NULL AND cp.test_id = $test_id))
    RETURN cp.id AS id,
           'DicomConfidentialityProfile' AS entity_type,
           'forward' AS direction,
           'dicom_relation' AS relation_reason,
           'HAS_CONFIDENTIALITY_PROFILE' AS relationship_id,
           coalesce(cp.attribute_id, cp.tag, cp.id) AS code,
           cp.name AS display,
           coalesce(cp.system_uri, 'http://gosmart.health/terminology/dicom-confidentiality') AS system_uri,
           {basic_profile: cp.basic_profile, tag: cp.tag} AS extra_props
    LIMIT $limit
}
RETURN id, entity_type, direction, relation_reason, relationship_id, code, display, system_uri, extra_props
LIMIT $limit
"""

_LOOKUP_CONCEPT_BY_ID_CYPHER: LiteralString = """
MATCH (c:Concept {id: $node_id})
WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
OPTIONAL MATCH (c)-[:BELONGS_TO_SYSTEM]->(cs:CodeSystem)
RETURN c.id AS id,
       c.vocabulary_id AS vocabulary_id,
       c.code AS code,
       c.display AS display,
       coalesce(c.system_uri, cs.system_uri, '') AS system_uri,
       cs.version AS system_version,
       c.coding_macro AS coding_macro,
       c.domain_id AS domain_id,
       c.concept_class_id AS concept_class_id,
       c.standard_concept AS standard_concept,
       c.invalid_reason AS invalid_reason,
       coalesce(c.is_deprecated, c.invalid_reason IS NOT NULL) AS is_deprecated,
       c.athena_concept_id AS athena_concept_id,
       coalesce(c.synonyms, []) AS synonyms,
       c.definition AS definition
LIMIT 1
"""

_LOOKUP_DICOM_BY_ID_CYPHER: LiteralString = """
MATCH (n {id: $node_id})
WHERE any(lbl IN labels(n) WHERE lbl IN [
    'DicomElement', 'DicomCIOD', 'DicomModule', 'DicomMacro', 'DicomSOPClass', 'DicomConfidentialityProfile'
])
  AND (($test_id IS NULL AND n.test_id IS NULL) OR ($test_id IS NOT NULL AND n.test_id = $test_id))
RETURN n.id AS id,
       head([lbl IN labels(n) WHERE lbl IN [
           'DicomElement', 'DicomCIOD', 'DicomModule', 'DicomMacro', 'DicomSOPClass', 'DicomConfidentialityProfile'
       ]]) AS entity_type,
       n.tag AS tag,
       n.tag_hex AS tag_hex,
       n.keyword AS keyword,
       coalesce(n.sop_class_uid, n.ciod_id, n.module_id, n.macro_id, n.attribute_id, n.tag_hex, n.id) AS code,
       n.name AS name,
       n.vr AS vr,
       n.vm AS vm,
       coalesce(n.is_retired, false) AS is_retired,
       n.description AS description,
       n.ciod_name AS ciod_name,
       properties(n)['modality'] AS modality,
       n.basic_profile AS basic_profile,
       n.link_to_standard AS link_to_standard,
       coalesce(n.system_uri, '') AS system_uri,
       n.coding_macro AS coding_macro
LIMIT 1
"""

_LOOKUP_DICOM_STRUCTURE_BY_CODE_CYPHER: LiteralString = """
MATCH (n)
WHERE any(lbl IN labels(n) WHERE lbl IN $labels)
  AND (($test_id IS NULL AND n.test_id IS NULL) OR ($test_id IS NOT NULL AND n.test_id = $test_id))
  AND (
      n.ciod_id = $code
      OR n.module_id = $code
      OR n.macro_id = $code
      OR n.sop_class_uid = $code
      OR n.attribute_id = $code
      OR n.tag = $code
  )
RETURN n.id AS id,
       head([lbl IN labels(n) WHERE lbl IN $labels]) AS entity_type,
       n.tag AS tag,
       n.tag_hex AS tag_hex,
       n.keyword AS keyword,
       coalesce(n.sop_class_uid, n.ciod_id, n.module_id, n.macro_id, n.attribute_id, n.tag_hex, n.id) AS code,
       n.name AS name,
       n.vr AS vr,
       n.vm AS vm,
       coalesce(n.is_retired, false) AS is_retired,
       n.description AS description,
       n.ciod_name AS ciod_name,
       properties(n)['modality'] AS modality,
       n.basic_profile AS basic_profile,
       n.link_to_standard AS link_to_standard,
       coalesce(n.system_uri, '') AS system_uri,
       n.coding_macro AS coding_macro
LIMIT 1
"""

_DICOM_STRUCTURE_RELATED_CYPHER: LiteralString = """
MATCH (n {id: $node_id})
CALL (n) {
    MATCH (s:DicomSOPClass)-[:IMPLEMENTS_CIOD]->(n:DicomCIOD)
    WHERE (($test_id IS NULL AND s.test_id IS NULL) OR ($test_id IS NOT NULL AND s.test_id = $test_id))
    RETURN s.id AS id,
           'DicomSOPClass' AS entity_type,
           'reverse' AS direction,
           'IMPLEMENTS_CIOD' AS relationship_id,
           s.sop_class_uid AS code,
           s.name AS display,
           coalesce(s.system_uri, 'http://gosmart.health/terminology/dicom-sop-class') AS system_uri,
           {modality: properties(s)['modality']} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (n:DicomSOPClass)-[:IMPLEMENTS_CIOD]->(c:DicomCIOD)
    WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
    RETURN c.id AS id,
           'DicomCIOD' AS entity_type,
           'forward' AS direction,
           'IMPLEMENTS_CIOD' AS relationship_id,
           c.ciod_id AS code,
           c.name AS display,
           coalesce(c.system_uri, 'http://gosmart.health/terminology/dicom-ciod') AS system_uri,
           {} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (n:DicomCIOD)-[hm:HAS_MODULE]->(m:DicomModule)
    WHERE (($test_id IS NULL AND m.test_id IS NULL) OR ($test_id IS NOT NULL AND m.test_id = $test_id))
    RETURN m.id AS id,
           'DicomModule' AS entity_type,
           'forward' AS direction,
           'HAS_MODULE' AS relationship_id,
           m.module_id AS code,
           m.name AS display,
           coalesce(m.system_uri, 'http://gosmart.health/terminology/dicom-module') AS system_uri,
           {usage: hm.usage, information_entity: hm.information_entity} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (c2:DicomCIOD)-[hm2:HAS_MODULE]->(n:DicomModule)
    WHERE (($test_id IS NULL AND c2.test_id IS NULL) OR ($test_id IS NOT NULL AND c2.test_id = $test_id))
    RETURN c2.id AS id,
           'DicomCIOD' AS entity_type,
           'reverse' AS direction,
           'HAS_MODULE' AS relationship_id,
           c2.ciod_id AS code,
           c2.name AS display,
           coalesce(c2.system_uri, 'http://gosmart.health/terminology/dicom-ciod') AS system_uri,
           {usage: hm2.usage, information_entity: hm2.information_entity} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (n:DicomCIOD)-[fg:HAS_FUNC_GROUP_MACRO]->(mc:DicomMacro)
    WHERE (($test_id IS NULL AND mc.test_id IS NULL) OR ($test_id IS NOT NULL AND mc.test_id = $test_id))
    RETURN mc.id AS id,
           'DicomMacro' AS entity_type,
           'forward' AS direction,
           'HAS_FUNC_GROUP_MACRO' AS relationship_id,
           mc.macro_id AS code,
           mc.name AS display,
           coalesce(mc.system_uri, 'http://gosmart.health/terminology/dicom-macro') AS system_uri,
           {usage: fg.usage, module_type: fg.module_type} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (c3:DicomCIOD)-[fg2:HAS_FUNC_GROUP_MACRO]->(n:DicomMacro)
    WHERE (($test_id IS NULL AND c3.test_id IS NULL) OR ($test_id IS NOT NULL AND c3.test_id = $test_id))
    RETURN c3.id AS id,
           'DicomCIOD' AS entity_type,
           'reverse' AS direction,
           'HAS_FUNC_GROUP_MACRO' AS relationship_id,
           c3.ciod_id AS code,
           c3.name AS display,
           coalesce(c3.system_uri, 'http://gosmart.health/terminology/dicom-ciod') AS system_uri,
           {usage: fg2.usage, module_type: fg2.module_type} AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (n)-[ue:USES_ELEMENT]->(el:DicomElement)
    WHERE (n:DicomModule OR n:DicomMacro)
      AND (($test_id IS NULL AND el.test_id IS NULL) OR ($test_id IS NOT NULL AND el.test_id = $test_id))
    RETURN el.id AS id,
           'DicomElement' AS entity_type,
           'forward' AS direction,
           'USES_ELEMENT' AS relationship_id,
           coalesce(el.tag_hex, el.id) AS code,
           el.name AS display,
           coalesce(el.system_uri, 'http://gosmart.health/terminology/dicom-tag') AS system_uri,
           {
               tag: el.tag,
               keyword: el.keyword,
               vr: el.vr,
               vm: el.vm,
               requirement_type: ue.requirement_type,
               path: ue.path
           } AS extra_props
    LIMIT $limit
    UNION ALL
    MATCH (el2:DicomElement)-[:HAS_CONFIDENTIALITY_PROFILE]->(n:DicomConfidentialityProfile)
    WHERE (($test_id IS NULL AND el2.test_id IS NULL) OR ($test_id IS NOT NULL AND el2.test_id = $test_id))
    RETURN el2.id AS id,
           'DicomElement' AS entity_type,
           'reverse' AS direction,
           'HAS_CONFIDENTIALITY_PROFILE' AS relationship_id,
           coalesce(el2.tag_hex, el2.id) AS code,
           el2.name AS display,
           coalesce(el2.system_uri, 'http://gosmart.health/terminology/dicom-tag') AS system_uri,
           {tag: el2.tag, keyword: el2.keyword, vr: el2.vr} AS extra_props
    LIMIT $limit
}
RETURN id, entity_type, direction, relationship_id, code, display, system_uri, extra_props
LIMIT $limit
"""

_CONCEPT_FULLTEXT_CYPHER: LiteralString = """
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
RETURN c.id AS id,
       c.vocabulary_id AS vocabulary_id,
       c.code AS code,
       c.display AS display,
       coalesce(c.system_uri, '') AS system_uri,
       c.coding_macro AS coding_macro,
       c.domain_id AS domain_id,
       c.concept_class_id AS concept_class_id,
       c.standard_concept AS standard_concept,
       c.invalid_reason AS invalid_reason,
       coalesce(c.is_deprecated, c.invalid_reason IS NOT NULL) AS is_deprecated,
       c.athena_concept_id AS athena_concept_id,
       coalesce(c.synonyms, [])[0..6] AS synonyms,
       score AS lexical_score
ORDER BY lexical_score DESC
LIMIT $candidate_limit
"""

_CONCEPT_PARENT_CONVERGENCE_CYPHER: LiteralString = """
UNWIND $seed_ids AS sid
MATCH (child:Concept {id: sid})-[:IS_A]->(parent:Concept)
WHERE (($test_id IS NULL AND parent.test_id IS NULL) OR ($test_id IS NOT NULL AND parent.test_id = $test_id))
  AND ($vocabs IS NULL OR parent.vocabulary_id IN $vocabs)
  AND ($domains IS NULL OR parent.domain_id IN $domains)
  AND (NOT $valid_only OR parent.invalid_reason IS NULL)
  AND (NOT $standard_only OR parent.standard_concept = 'S')
WITH parent, count(DISTINCT sid) AS convergence
RETURN parent.id AS id,
       parent.vocabulary_id AS vocabulary_id,
       parent.code AS code,
       parent.display AS display,
       coalesce(parent.system_uri, '') AS system_uri,
       parent.coding_macro AS coding_macro,
       parent.domain_id AS domain_id,
       parent.concept_class_id AS concept_class_id,
       parent.standard_concept AS standard_concept,
       parent.invalid_reason AS invalid_reason,
       coalesce(parent.is_deprecated, parent.invalid_reason IS NOT NULL) AS is_deprecated,
       parent.athena_concept_id AS athena_concept_id,
       coalesce(parent.synonyms, [])[0..6] AS synonyms,
       convergence
ORDER BY convergence DESC
LIMIT $parent_limit
"""

_HYDRATE_CONCEPT_ATTRS_CYPHER: LiteralString = """
UNWIND $concept_ids AS cid
MATCH (c:Concept {id: cid})
OPTIONAL MATCH (c)-[r:HAS_ATTRIBUTE]->(a:Concept)
WHERE (($test_id IS NULL AND a.test_id IS NULL) OR ($test_id IS NOT NULL AND a.test_id = $test_id))
WITH cid, collect(DISTINCT r.relationship_id + ': ' + a.display)[0..5] AS attrs
RETURN cid AS id, attrs
"""

_RELATED_FORWARD_CYPHER: LiteralString = """
MATCH (c:Concept {vocabulary_id: $vocab, code: $code})
WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
MATCH (c)-[r:IS_A|MAPS_TO|REPLACED_BY|HAS_ATTRIBUTE]->(dst:Concept)
WHERE (($test_id IS NULL AND dst.test_id IS NULL) OR ($test_id IS NOT NULL AND dst.test_id = $test_id))
  AND (NOT $valid_only OR dst.invalid_reason IS NULL)
RETURN dst.id AS id,
       'forward' AS direction,
       type(r) AS rel_type,
       coalesce(r.relationship_id, type(r)) AS relationship_id,
       r.equivalence AS equivalence,
       dst.vocabulary_id AS vocabulary_id,
       dst.code AS code,
       dst.display AS display,
       coalesce(dst.system_uri, '') AS system_uri,
       dst.coding_macro AS coding_macro,
       dst.domain_id AS domain_id,
       dst.concept_class_id AS concept_class_id,
       dst.standard_concept AS standard_concept,
       dst.invalid_reason AS invalid_reason
LIMIT $limit
"""

_RELATED_REVERSE_CYPHER: LiteralString = """
MATCH (c:Concept {vocabulary_id: $vocab, code: $code})
WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
MATCH (src:Concept)-[r:IS_A|MAPS_TO|REPLACED_BY|HAS_ATTRIBUTE]->(c)
WHERE (($test_id IS NULL AND src.test_id IS NULL) OR ($test_id IS NOT NULL AND src.test_id = $test_id))
  AND (NOT $valid_only OR src.invalid_reason IS NULL)
RETURN src.id AS id,
       'reverse' AS direction,
       type(r) AS rel_type,
       coalesce(r.relationship_id, type(r)) AS relationship_id,
       r.equivalence AS equivalence,
       src.vocabulary_id AS vocabulary_id,
       src.code AS code,
       src.display AS display,
       coalesce(src.system_uri, '') AS system_uri,
       src.coding_macro AS coding_macro,
       src.domain_id AS domain_id,
       src.concept_class_id AS concept_class_id,
       src.standard_concept AS standard_concept,
       src.invalid_reason AS invalid_reason
LIMIT $limit
"""

_RELATED_SHARED_ATTRS_CYPHER: LiteralString = """
MATCH (c:Concept {vocabulary_id: $vocab, code: $code})
WHERE (($test_id IS NULL AND c.test_id IS NULL) OR ($test_id IS NOT NULL AND c.test_id = $test_id))
MATCH (c)-[:HAS_ATTRIBUTE]->(axis:Concept)
WHERE (($test_id IS NULL AND axis.test_id IS NULL) OR ($test_id IS NOT NULL AND axis.test_id = $test_id))
  AND COUNT { (axis)<-[:HAS_ATTRIBUTE]-() } <= $max_axis_degree
WITH c, axis
MATCH (other:Concept)-[:HAS_ATTRIBUTE]->(axis)
WHERE other.id <> c.id
  AND (($test_id IS NULL AND other.test_id IS NULL) OR ($test_id IS NOT NULL AND other.test_id = $test_id))
  AND (NOT $valid_only OR other.invalid_reason IS NULL)
  AND other.vocabulary_id = c.vocabulary_id
WITH other,
     count(DISTINCT axis) AS shared_count,
     collect(DISTINCT axis.display)[0..5] AS shared_axes
WHERE shared_count >= $min_shared_axes
RETURN other.id AS id,
       shared_count,
       shared_axes,
       other.vocabulary_id AS vocabulary_id,
       other.code AS code,
       other.display AS display,
       coalesce(other.system_uri, '') AS system_uri,
       other.coding_macro AS coding_macro,
       other.domain_id AS domain_id,
       other.concept_class_id AS concept_class_id,
       other.standard_concept AS standard_concept,
       other.invalid_reason AS invalid_reason
ORDER BY shared_count DESC, other.display ASC
LIMIT $limit
"""

_EXPAND_DESCENDANTS_CYPHER_TEMPLATE = """
MATCH p = (desc:Concept)-[:IS_A*1..{max_depth}]->(root:Concept {{vocabulary_id: $vocab, code: $code}})
WHERE (($test_id IS NULL AND root.test_id IS NULL) OR ($test_id IS NOT NULL AND root.test_id = $test_id))
  AND (($test_id IS NULL AND desc.test_id IS NULL) OR ($test_id IS NOT NULL AND desc.test_id = $test_id))
  AND (NOT $valid_only OR desc.invalid_reason IS NULL)
WITH desc, min(length(p)) AS depth
RETURN desc.id AS id,
       depth,
       desc.vocabulary_id AS vocabulary_id,
       desc.code AS code,
       desc.display AS display,
       coalesce(desc.system_uri, '') AS system_uri,
       desc.coding_macro AS coding_macro,
       desc.domain_id AS domain_id,
       desc.concept_class_id AS concept_class_id,
       desc.standard_concept AS standard_concept,
       desc.invalid_reason AS invalid_reason,
       coalesce(desc.is_deprecated, desc.invalid_reason IS NOT NULL) AS is_deprecated
ORDER BY depth ASC, desc.display ASC
LIMIT $limit
"""

_CROSSWALK_CYPHER: LiteralString = """
MATCH (src:Concept {vocabulary_id: $vocab, code: $code})
WHERE (($test_id IS NULL AND src.test_id IS NULL) OR ($test_id IS NOT NULL AND src.test_id = $test_id))
CALL (src) {
    MATCH (src)-[r:MAPS_TO]->(dst:Concept)
    WHERE (($test_id IS NULL AND dst.test_id IS NULL) OR ($test_id IS NOT NULL AND dst.test_id = $test_id))
      AND ($target_vocabs IS NULL OR dst.vocabulary_id IN $target_vocabs)
    RETURN dst AS target,
           'forward' AS direction,
           'maps_to' AS reason,
           coalesce(r.relationship_id, 'Maps to') AS relationship_id,
           r.equivalence AS equivalence,
           1 AS hops
    UNION ALL
    MATCH (dst:Concept)-[r:MAPS_TO]->(src)
    WHERE (($test_id IS NULL AND dst.test_id IS NULL) OR ($test_id IS NOT NULL AND dst.test_id = $test_id))
      AND ($target_vocabs IS NULL OR dst.vocabulary_id IN $target_vocabs)
    RETURN dst AS target,
           'reverse' AS direction,
           'mapped_from' AS reason,
           coalesce(r.relationship_id, 'Maps to') AS relationship_id,
           r.equivalence AS equivalence,
           1 AS hops
    UNION ALL
    MATCH (src)-[:MAPS_TO]->(mid:Concept)<-[r2:MAPS_TO]-(dst:Concept)
    WHERE $max_hops >= 2
      AND dst.id <> src.id
      AND (($test_id IS NULL AND mid.test_id IS NULL) OR ($test_id IS NOT NULL AND mid.test_id = $test_id))
      AND (($test_id IS NULL AND dst.test_id IS NULL) OR ($test_id IS NOT NULL AND dst.test_id = $test_id))
      AND ($target_vocabs IS NULL OR dst.vocabulary_id IN $target_vocabs)
    RETURN dst AS target,
           'both' AS direction,
           'maps_to' AS reason,
           '2-hop Maps to via ' + mid.vocabulary_id + ':' + mid.code AS relationship_id,
           r2.equivalence AS equivalence,
           2 AS hops
}
WITH target, direction, reason, relationship_id, equivalence, min(hops) AS hops
RETURN target.id AS id,
       direction,
       reason,
       relationship_id,
       equivalence,
       hops,
       target.vocabulary_id AS vocabulary_id,
       target.code AS code,
       target.display AS display,
       coalesce(target.system_uri, '') AS system_uri,
       target.coding_macro AS coding_macro,
       target.domain_id AS domain_id,
       target.concept_class_id AS concept_class_id,
       target.standard_concept AS standard_concept,
       target.invalid_reason AS invalid_reason
ORDER BY hops ASC, target.vocabulary_id ASC, target.code ASC
LIMIT $limit
"""

_SUBSUMES_CYPHER_TEMPLATE = """
MATCH (a:Concept {{vocabulary_id: $a_vocab, code: $a_code}})
WHERE (($test_id IS NULL AND a.test_id IS NULL) OR ($test_id IS NOT NULL AND a.test_id = $test_id))
MATCH (b:Concept {{vocabulary_id: $b_vocab, code: $b_code}})
WHERE (($test_id IS NULL AND b.test_id IS NULL) OR ($test_id IS NOT NULL AND b.test_id = $test_id))
RETURN a.id = b.id AS is_equivalent,
       EXISTS {{ (b)-[:IS_A*1..{max_depth}]->(a) }} AS a_subsumes_b,
       EXISTS {{ (a)-[:IS_A*1..{max_depth}]->(b) }} AS b_subsumes_a
LIMIT 1
"""

_DICOM_ELEMENT_FULLTEXT_CYPHER: LiteralString = """
MATCH (e:DicomElement)
SEARCH e IN (
    FULLTEXT INDEX dicom_element_fulltext_idx
    FOR $lucene_query
    LIMIT $index_limit
) SCORE AS score
WHERE (($test_id IS NULL AND e.test_id IS NULL) OR ($test_id IS NOT NULL AND e.test_id = $test_id))
  AND (NOT $valid_only OR coalesce(e.is_retired, false) = false)
RETURN e.id AS id,
       'DicomElement' AS entity_type,
       e.tag AS tag,
       e.tag_hex AS tag_hex,
       e.keyword AS keyword,
       e.name AS name,
       e.vr AS vr,
       e.vm AS vm,
       coalesce(e.is_retired, false) AS is_retired,
       e.description AS description,
       coalesce(e.system_uri, 'http://gosmart.health/terminology/dicom-tag') AS system_uri,
       e.coding_macro AS coding_macro,
       score AS lexical_score
ORDER BY lexical_score DESC
LIMIT $limit
"""

_DICOM_STRUCTURE_FULLTEXT_CYPHER: LiteralString = """
MATCH (n)
SEARCH n IN (
    FULLTEXT INDEX dicom_structure_fulltext_idx
    FOR $lucene_query
    LIMIT $index_limit
) SCORE AS score
WHERE (($test_id IS NULL AND n.test_id IS NULL) OR ($test_id IS NOT NULL AND n.test_id = $test_id))
  AND any(lbl IN labels(n) WHERE lbl IN $labels)
RETURN n.id AS id,
       head([lbl IN labels(n) WHERE lbl IN $labels]) AS entity_type,
       coalesce(n.sop_class_uid, n.ciod_id, n.module_id, n.macro_id, n.attribute_id, n.id) AS code,
       n.sop_class_uid AS sop_class_uid,
       n.ciod_id AS ciod_id,
       n.module_id AS module_id,
       n.macro_id AS macro_id,
       n.attribute_id AS attribute_id,
       n.tag AS tag,
       n.basic_profile AS basic_profile,
       n.name AS name,
       n.description AS description,
       n.ciod_name AS ciod_name,
       properties(n)['modality'] AS modality,
       n.link_to_standard AS link_to_standard,
       coalesce(n.system_uri, '') AS system_uri,
       score AS lexical_score
ORDER BY lexical_score DESC
LIMIT $limit
"""


# -----------------------------------------------------------------------------
# Pure Helpers
# -----------------------------------------------------------------------------

_FULLTEXT_INDEX_LIMIT_MAX = 100_000


def _compute_fulltext_index_limit(
    target_limit: int,
    *,
    has_filters: bool = False,
    test_id: Optional[str] = None,
) -> int:
    """Size the mandatory Cypher 25 `SEARCH ... FULLTEXT INDEX ... LIMIT` headroom.

    Full-text `SEARCH` evaluates enclosing `MATCH ... WHERE` predicates as post-filters after
    retrieving `top_k` Lucene hits. Over-fetching proportional to filter selectivity prevents
    candidate starvation when narrowing by vocabularies, domains, labels, or `test_id`.
    """
    safe_target = max(int(target_limit), 1)
    if test_id is not None:
        raw = max(safe_target * 50, 20_000)
    elif has_filters:
        raw = max(safe_target * 25, 2_500)
    else:
        raw = max(safe_target * 5, 250)
    return min(raw, _FULLTEXT_INDEX_LIMIT_MAX)


def escape_lucene_term(term: str) -> str:
    """Escape Lucene reserved characters and neutralize standalone boolean operators."""
    if term in _LUCENE_BOOLEAN_OPS:
        return term.lower()
    return _LUCENE_SPECIAL_RE.sub(r"\\\1", term)


def build_lucene_query(text: str) -> str:
    """Sanitize a free-text query string into a safe Lucene token query."""
    tokens = [t for t in re.split(r"\s+", text.strip()) if t]
    if not tokens:
        return ""
    escaped = [escape_lucene_term(t) for t in tokens]
    return " ".join(escaped)


def build_dicom_structure_lucene_query(text: str) -> str:
    """Build a case-insensitive Lucene query for ``dicom_structure_fulltext_idx`` boosting ``name`` matches."""
    tokens = [t for t in re.split(r"\s+", text.strip()) if t]
    if not tokens:
        return ""
    escaped = [escape_lucene_term(t) for t in tokens]
    joined = " ".join(escaped)
    if len(escaped) == 1:
        return f"name:({joined})^4 {joined}"
    return f'name:("{joined}")^6 name:({joined})^3 ({joined})'


def _compute_dicom_name_match_bonus(query_text: str, row: Dict[str, Any]) -> float:
    """Compute a case-insensitive name/keyword relevance bonus favoring ``name`` token matches over prose."""
    norm_query_compact = "".join(query_text.strip().lower().split())
    if not norm_query_compact:
        return 0.0

    for exact_field in (row.get("keyword"), row.get("name"), row.get("tag_hex"), row.get("code")):
        if exact_field and "".join(str(exact_field).strip().lower().split()) == norm_query_compact:
            return 0.20

    query_tokens = _ALPHA_NUM_TOKEN_RE.findall(query_text.lower())
    if not query_tokens:
        return 0.0
    unique_query_tokens = list(dict.fromkeys(query_tokens))

    name_text = str(row.get("name") or "").strip().lower()
    name_tokens = _ALPHA_NUM_TOKEN_RE.findall(name_text)
    if not name_tokens:
        return 0.0

    name_token_set = set(name_tokens)
    word_hits = sum(1 for tok in unique_query_tokens if tok in name_token_set)
    if word_hits == len(unique_query_tokens):
        prefix_bonus = 0.03 if name_tokens[: len(query_tokens)] == query_tokens else 0.0
        conciseness_bonus = 0.02 * (len(unique_query_tokens) / max(len(name_tokens), 1))
        return round(0.14 + prefix_bonus + conciseness_bonus, 4)

    if word_hits > 0:
        return round(0.07 * (word_hits / len(unique_query_tokens)), 4)

    return 0.0


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two numeric vectors (handles non-unit vectors safely)."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = math.sumprod(vec_a, vec_b)
    norm_a = math.sumprod(vec_a, vec_a)
    norm_b = math.sumprod(vec_b, vec_b)
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def _normalize_dicom_tag(raw: str) -> Tuple[str, str]:
    """Normalize DICOM tag input like '(0018,0050)' or '00180050' into (tag_hex, formatted_tag)."""
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", raw).upper()
    if len(hex_only) == 8:
        return hex_only, f"({hex_only[:4]},{hex_only[4:]})"
    return raw.strip().upper(), raw.strip()


def _vocab_lookup_candidates(vocabulary_id: str) -> Tuple[str, ...]:
    trimmed = vocabulary_id.strip()
    if trimmed.upper() == "ICD10":
        return ("ICD10", "ICD10CM", "ICD10PCS")
    return (trimmed,)


def _build_concept_hit(
    row: Dict[str, Any],
    *,
    score: float,
    match_sources: List[MatchSource],
    lexical_score: Optional[float] = None,
    vector_score: Optional[float] = None,
    related: Optional[List[RelatedConceptHit]] = None,
) -> SearchHit:
    system_uri = str(row.get("system_uri") or "")
    code = str(row.get("code") or "")
    display = str(row.get("display") or "")
    macro = str(row.get("coding_macro") or f"{system_uri}|{code}|{display}")
    props: Dict[str, Any] = {
        "vocabulary": row.get("vocabulary_id"),
        "domain": row.get("domain_id"),
        "concept_class": row.get("concept_class_id"),
        "standard": row.get("standard_concept"),
        "deprecated": bool(row.get("is_deprecated") or row.get("invalid_reason") is not None),
    }
    if row.get("invalid_reason"):
        props["invalid_reason"] = row["invalid_reason"]
    if row.get("athena_concept_id") is not None:
        props["athena_concept_id"] = row["athena_concept_id"]
    if row.get("synonyms"):
        props["synonyms"] = list(row["synonyms"])
    if row.get("definition"):
        props["definition"] = row["definition"]
    if row.get("depth") is not None:
        props["depth"] = row["depth"]
    return SearchHit(
        id=str(row["id"]),
        entity_type=SearchEntityType.CONCEPT,
        score=score,
        lexical_score=lexical_score,
        vector_score=vector_score,
        match_sources=match_sources,
        coding=FHIRCoding(
            system=system_uri,
            code=code,
            display=display,
            version=row.get("system_version"),
        ),
        macro=macro,
        properties=props,
        related=related or [],
    )


def _build_dicom_hit(
    row: Dict[str, Any],
    *,
    score: float,
    match_sources: List[MatchSource],
    lexical_score: Optional[float] = None,
    vector_score: Optional[float] = None,
    related: Optional[List[RelatedConceptHit]] = None,
) -> SearchHit:
    entity_type = SearchEntityType(str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value))
    system_uri = str(row.get("system_uri") or "http://gosmart.health/terminology/dicom-tag")
    display = str(row.get("name") or "")
    if entity_type == SearchEntityType.DICOM_ELEMENT:
        code = str(row.get("tag_hex") or row.get("code") or "")
        macro = str(row.get("coding_macro") or f"{system_uri}|{code}|{display}")
        props: Dict[str, Any] = {
            "tag": row.get("tag"),
            "tag_hex": row.get("tag_hex"),
            "keyword": row.get("keyword"),
            "vr": row.get("vr"),
            "vm": row.get("vm"),
            "retired": bool(row.get("is_retired", False)),
        }
        if row.get("description"):
            props["description"] = row["description"]
    else:
        code = str(row.get("code") or "")
        macro = f"{system_uri}|{code}|{display}"
        props = {}
        if row.get("description"):
            props["description"] = row["description"]
        if row.get("ciod_name"):
            props["ciod_name"] = row["ciod_name"]
        if row.get("modality"):
            props["modality"] = row["modality"]
        if row.get("basic_profile"):
            props["basic_profile"] = row["basic_profile"]
        if row.get("tag"):
            props["tag"] = row["tag"]
        if row.get("link_to_standard"):
            props["link_to_standard"] = row["link_to_standard"]

    return SearchHit(
        id=str(row["id"]),
        entity_type=entity_type,
        score=score,
        lexical_score=lexical_score,
        vector_score=vector_score,
        match_sources=match_sources,
        coding=FHIRCoding(system=system_uri, code=code, display=display),
        macro=macro,
        properties={k: v for k, v in props.items() if v is not None},
        related=related or [],
    )


def _map_rel_type_to_reason(rel_type: str, direction: RelationDirection) -> MatchSource:
    if rel_type == "IS_A":
        return MatchSource.IS_A_PARENT if direction == RelationDirection.FORWARD else MatchSource.IS_A_CHILD
    if rel_type == "MAPS_TO":
        return MatchSource.MAPS_TO if direction == RelationDirection.FORWARD else MatchSource.MAPPED_FROM
    if rel_type == "REPLACED_BY":
        return MatchSource.REPLACED_BY if direction == RelationDirection.FORWARD else MatchSource.REPLACES
    if rel_type == "HAS_ATTRIBUTE":
        return MatchSource.HAS_ATTRIBUTE if direction == RelationDirection.FORWARD else MatchSource.USED_AS_ATTRIBUTE_BY
    return MatchSource.SHARED_ATTRIBUTE


def _build_candidate_embedding_text(row: Dict[str, Any], attrs: Sequence[str]) -> str:
    vocab = row.get("vocabulary_id") or ""
    domain = row.get("domain_id") or ""
    code = row.get("code") or ""
    display = row.get("display") or ""
    parts = [f"{vocab} {domain} ({code}): {display}".strip()]
    syns = row.get("synonyms") or []
    if syns:
        parts.append("Synonyms: " + "; ".join(str(s) for s in syns[:4]))
    if attrs:
        parts.append("Attributes: " + "; ".join(attrs[:4]))
    return " | ".join(parts)


def _build_dicom_candidate_embedding_text(row: Dict[str, Any]) -> str:
    """Build contextualized runtime embedding text for any DICOM dictionary node."""
    entity_type = str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
    name = str(row.get("name") or "").strip()
    desc = " ".join(str(row.get("description") or "").split())[:360]

    if entity_type == SearchEntityType.DICOM_ELEMENT.value:
        tag = row.get("tag") or row.get("tag_hex") or row.get("code") or ""
        keyword = row.get("keyword") or ""
        vr = row.get("vr") or ""
        vr_part = f" [{vr}]" if vr else ""
        head = f"DICOM Element {tag} {keyword}{vr_part}: {name}".strip()
        return f"{head} | {desc}" if desc else head

    if entity_type == SearchEntityType.DICOM_SOP_CLASS.value:
        uid = row.get("sop_class_uid") or row.get("code") or ""
        ctx_items = [
            str(p)
            for p in (
                row.get("ciod_name"),
                f"Modality {row['modality']}" if row.get("modality") else None,
            )
            if p
        ]
        ctx = f" ({', '.join(ctx_items)})" if ctx_items else ""
        head = f"DICOM SOP Class {uid}{ctx}: {name}".strip()
        return f"{head} | {desc}" if desc else head

    if entity_type == SearchEntityType.DICOM_CIOD.value:
        cid = row.get("ciod_id") or row.get("code") or ""
        ctx_items = [
            str(p)
            for p in (
                cid,
                f"Modality {row['modality']}" if row.get("modality") else None,
            )
            if p
        ]
        ctx = f" ({', '.join(ctx_items)})" if ctx_items else ""
        head = f"DICOM CIOD{ctx}: {name}".strip()
        return f"{head} | {desc}" if desc else head

    if entity_type == SearchEntityType.DICOM_MODULE.value:
        mid = row.get("module_id") or row.get("code") or ""
        ctx = f" ({mid})" if mid else ""
        head = f"DICOM Module{ctx}: {name}".strip()
        return f"{head} | {desc}" if desc else head

    if entity_type == SearchEntityType.DICOM_MACRO.value:
        mac_id = row.get("macro_id") or row.get("code") or ""
        ctx = f" ({mac_id})" if mac_id else ""
        head = f"DICOM Macro{ctx}: {name}".strip()
        return f"{head} | {desc}" if desc else head

    if entity_type == SearchEntityType.DICOM_CONFIDENTIALITY_PROFILE.value:
        tag = row.get("tag") or ""
        attr_id = row.get("attribute_id") or row.get("code") or ""
        bp = row.get("basic_profile") or ""
        id_part = f" [{attr_id}]" if attr_id else ""
        bp_part = f" (Basic Profile {bp})" if bp else ""
        return f"DICOM PS3.15 Confidentiality Profile {tag}{id_part}{bp_part}: {name}".strip()

    code = row.get("code") or ""
    head = f"DICOM {entity_type} ({code}): {name}".strip()
    return f"{head} | {desc}" if desc else head


def _run_coro_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    """Execute an async coroutine safely from synchronous code (including inside running Jupyter loops)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result_box: List[_T] = []
    error_box: List[BaseException] = []

    def _runner() -> None:
        try:
            result_box.append(asyncio.run(coro))
        except BaseException as exc:  # pragma: no cover - thread bridge error relay
            error_box.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if error_box:
        raise error_box[0]
    return result_box[0]


# -----------------------------------------------------------------------------
# SearchService
# -----------------------------------------------------------------------------


class SearchService:
    """Unified Clinical Terminology & DICOM Dictionary search and ontology traversal service."""

    def __init__(
        self,
        *,
        client: Optional[Neo4jClient] = None,
        embedding_service: Optional[EmbeddingService] = None,
        nlu_service: Optional[NLUParserProtocol] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.client = client or neo4j_client
        self.llm_config_service = LLMConfigService(client=self.client, settings=self.settings)
        self.embedding_service = embedding_service or EmbeddingService(
            client=self.client,
            llm_config_service=self.llm_config_service,
            settings=self.settings,
        )
        self._owns_default_nlu = nlu_service is None
        self.nlu_service: NLUParserProtocol = nlu_service or ClinicalNLUService(
            client=self.client,
            llm_config_service=self.llm_config_service,
            settings=self.settings,
        )

    def _use_graph_actor(self) -> bool:
        return self.settings.SEARCH_ACTORS_ENABLED and self.client is neo4j_client

    def _use_embedding_actor(self) -> bool:
        return (
            self.settings.SEARCH_ACTORS_ENABLED
            and self.client is neo4j_client
            and isinstance(self.embedding_service, EmbeddingService)
            and self.embedding_service._embed_fn is None
        )

    async def _execute_read(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        if self._use_graph_actor():
            return await search_actor_runtime.execute_read_async(
                query,
                parameters,
                settings=self.settings,
                client=self.client,
            )
        return await self.client.execute_query(query, parameters)

    @staticmethod
    def _merge_warnings(target: List[str], additions: Sequence[str]) -> None:
        for msg in additions:
            if msg and msg not in target:
                target.append(msg)

    # -------------------------------------------------------------------------
    # High-Level Unified Entrypoint
    # -------------------------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        entity_types: Optional[Sequence[SearchEntityType | str]] = None,
        vocabularies: Optional[Sequence[str]] = None,
        domains: Optional[Sequence[str]] = None,
        valid_only: bool = True,
        standard_only: bool = False,
        include_related: bool = False,
        related_direction: RelationDirection = RelationDirection.BOTH,
        related_limit: int = 12,
        include_shared_attributes: bool = True,
        rerank_with_embeddings: bool = True,
        expand_with_llm: Optional[bool] = None,
        embedding_tag: str = DEFAULT_EMBEDDING_CONFIG_TAG,
        limit: int = 10,
        test_id: Optional[str] = None,
    ) -> SearchResponse:
        """Execute a unified, NLU-guided search across Clinical Concepts and/or DICOM Dictionary entities."""
        t0 = time.perf_counter()
        norm_test_id = normalize_test_id(test_id)
        warnings: List[str] = []
        context_notes: List[str] = []
        should_expand = False

        if isinstance(self.nlu_service, ClinicalNLUService):
            if self._owns_default_nlu:
                self.nlu_service.llm_config_service = self.llm_config_service
            nlu, context_notes, should_expand = await self.nlu_service.prepare_parse_async(
                query,
                test_id=norm_test_id,
                expand_with_llm=expand_with_llm,
            )
        elif isinstance(self.nlu_service, StubNLUService):
            nlu = await self.nlu_service.parse_async(
                query,
                test_id=norm_test_id,
                expand_with_llm=expand_with_llm,
            )
        else:
            nlu = await self.nlu_service.parse_async(query)

        self._merge_warnings(warnings, nlu.warnings)

        explicit_entity_types = normalize_entity_types(entity_types)
        target_entity_types = self._resolve_entity_types(explicit_entity_types, nlu)

        explicit_vocabs: Optional[List[str]] = (
            [v.strip() for v in vocabularies if v and v.strip()] if vocabularies else None
        )
        resolved_vocabs: Optional[List[str]] = (
            explicit_vocabs
            if explicit_vocabs is not None
            else (list(nlu.inferred_vocabularies) if nlu.inferred_vocabularies else None)
        )
        resolved_domains: Optional[List[str]] = (
            [d.strip() for d in domains if d and d.strip()]
            if domains
            else (list(nlu.inferred_domains) if nlu.inferred_domains else None)
        )

        if not nlu.normalized_query and not nlu.extracted_codes:
            return SearchResponse(
                query=query,
                nlu=nlu,
                total_hits=0,
                hits=[],
                warnings=warnings,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 1) Pure ontology graph intents (RELATED_LOOKUP, CROSSWALK, EXPAND_SUBTYPES)
        if nlu.extracted_codes and nlu.intent in {
            NLUIntent.RELATED_LOOKUP,
            NLUIntent.CROSSWALK,
            NLUIntent.EXPAND_SUBTYPES,
        }:
            hits = await self._handle_code_intent(
                nlu=nlu,
                include_related=include_related,
                related_direction=related_direction,
                related_limit=related_limit,
                include_shared_attributes=include_shared_attributes,
                valid_only=valid_only,
                rerank_with_embeddings=rerank_with_embeddings,
                embedding_tag=embedding_tag,
                limit=limit,
                test_id=norm_test_id,
                warnings=warnings,
            )
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return SearchResponse(
                query=query,
                nlu=nlu,
                total_hits=len(hits),
                hits=hits,
                warnings=warnings,
                duration_ms=duration_ms,
            )

        # 2) Unified Discovery Pipeline (SEARCH & EXACT_LOOKUP):
        #    Wave 1 runs deterministic lookups, LLM phrase synthesis, primary query embedding,
        #    and primary Clinical/DICOM retrieval + candidate embedding concurrently.
        #    Wave 2 runs synthesized phrases concurrently and batch-embeds only delta candidates.
        deterministic_by_id: Dict[str, SearchHit] = {}
        det_resolved_eagerly = False
        if nlu.extracted_codes and nlu.rewritten_query is None:
            det_warnings: List[str] = []
            deterministic_by_id = await self._lookup_deterministic_codes(
                nlu.extracted_codes,
                include_related=include_related,
                related_direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                related_limit=related_limit,
                test_id=norm_test_id,
                warnings=det_warnings,
            )
            self._merge_warnings(warnings, det_warnings)
            det_resolved_eagerly = True

        primary_phrase = self._resolve_primary_discovery_phrase(query=query, nlu=nlu)

        # When codes were extracted, search BOTH Clinical Concepts and DICOM entities by default
        # so queries like "LOINC 87279-6" discover related terminology & DICOM attributes together.
        if explicit_entity_types is not None:
            expansion_entity_types = target_entity_types
        elif nlu.extracted_codes:
            expansion_entity_types = sorted(DEFAULT_UNIFIED_ENTITY_TYPES, key=lambda et: et.value)
        else:
            expansion_entity_types = target_entity_types

        expansion_vocabs = explicit_vocabs if nlu.extracted_codes else resolved_vocabs

        discovered_hits = await self._execute_two_wave_discovery(
            query=query,
            nlu=nlu,
            context_notes=context_notes,
            should_expand=should_expand,
            primary_phrase=primary_phrase,
            deterministic_by_id=deterministic_by_id,
            det_resolved_eagerly=det_resolved_eagerly,
            include_related=include_related,
            related_direction=related_direction,
            include_shared_attributes=include_shared_attributes,
            related_limit=related_limit,
            entity_types=expansion_entity_types,
            vocabularies=expansion_vocabs,
            domains=resolved_domains,
            valid_only=valid_only,
            standard_only=standard_only,
            rerank_with_embeddings=rerank_with_embeddings,
            embedding_tag=embedding_tag,
            limit=limit,
            test_id=norm_test_id,
            warnings=warnings,
        )

        if include_related and discovered_hits:
            await self._attach_related_to_hits(
                discovered_hits,
                direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                valid_only=valid_only,
                related_limit=related_limit,
                test_id=norm_test_id,
            )

        hits = (list(deterministic_by_id.values()) + discovered_hits)[:limit]
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return SearchResponse(
            query=query,
            nlu=nlu,
            total_hits=len(hits),
            hits=hits,
            warnings=warnings,
            duration_ms=duration_ms,
        )

    def search_sync(self, query: str, **kwargs: Any) -> SearchResponse:
        """Synchronous convenience wrapper around ``search``."""
        return _run_coro_sync(self.search(query, **kwargs))

    # -------------------------------------------------------------------------
    # Granular Lookup & Ontology Graph Primitives
    # -------------------------------------------------------------------------

    async def lookup_code(
        self,
        vocabulary_id: str,
        code: str,
        *,
        resolve_deprecated: bool = True,
        include_related: bool = False,
        related_direction: RelationDirection = RelationDirection.BOTH,
        include_shared_attributes: bool = True,
        related_limit: int = 12,
        test_id: Optional[str] = None,
    ) -> Optional[SearchHit]:
        """Exact O(1) indexed lookup of a clinical ``(:Concept {vocabulary_id, code})``."""
        norm_test_id = normalize_test_id(test_id)
        rows: List[Dict[str, Any]] = []
        for candidate_vocab in _vocab_lookup_candidates(vocabulary_id):
            rows = await self._execute_read(
                _LOOKUP_CONCEPT_CYPHER,
                {"vocab": candidate_vocab, "code": code.strip(), "test_id": norm_test_id},
            )
            if rows:
                break
        if not rows:
            return None

        row = rows[0]
        related: List[RelatedConceptHit] = []
        if include_related:
            related = await self.find_related_concepts(
                row["vocabulary_id"],
                row["code"],
                direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                limit=related_limit,
                test_id=norm_test_id,
            )
        elif resolve_deprecated and row.get("invalid_reason") is not None:
            forward_rels = await self.find_related_concepts(
                row["vocabulary_id"],
                row["code"],
                direction=RelationDirection.FORWARD,
                include_shared_attributes=False,
                limit=6,
                test_id=norm_test_id,
            )
            related = [r for r in forward_rels if r.relation_reason in {MatchSource.REPLACED_BY, MatchSource.MAPS_TO}]

        return _build_concept_hit(
            row,
            score=1.0,
            match_sources=[MatchSource.EXACT_CODE],
            related=related,
        )

    async def lookup_dicom(
        self,
        tag_or_keyword: str,
        *,
        include_related: bool = False,
        related_limit: int = 12,
        test_id: Optional[str] = None,
    ) -> Optional[SearchHit]:
        """Direct lookup of a DICOM Data Element (tag/hex/keyword) or SOP Class UID."""
        raw = tag_or_keyword.strip()
        if not raw:
            return None
        norm_test_id = normalize_test_id(test_id)

        if raw.startswith("1.2.840.10008."):
            rows = await self._execute_read(
                _LOOKUP_DICOM_SOP_CYPHER,
                {"uid": raw, "test_id": norm_test_id},
            )
            if not rows:
                return None
            return _build_dicom_hit(rows[0], score=1.0, match_sources=[MatchSource.EXACT_CODE])

        tag_hex, tag_formatted = _normalize_dicom_tag(raw)
        rows = await self._execute_read(
            _LOOKUP_DICOM_ELEMENT_CYPHER,
            {
                "tag_hex": tag_hex,
                "tag_formatted": tag_formatted,
                "raw": raw,
                "test_id": norm_test_id,
            },
        )
        if not rows:
            return None

        row = rows[0]
        related: List[RelatedConceptHit] = []
        if include_related:
            rel_rows = await self._execute_read(
                _DICOM_ELEMENT_RELATED_CYPHER,
                {"node_id": row["id"], "limit": related_limit, "test_id": norm_test_id},
            )
            for rr in rel_rows:
                sys_uri = str(rr.get("system_uri") or "")
                c_code = str(rr.get("code") or "")
                disp = str(rr.get("display") or "")
                related.append(
                    RelatedConceptHit(
                        id=str(rr["id"]),
                        entity_type=SearchEntityType(str(rr["entity_type"])),
                        direction=RelationDirection(str(rr["direction"])),
                        relation_reason=MatchSource.DICOM_RELATION,
                        relationship_id=str(rr.get("relationship_id") or ""),
                        score=_RELATION_BASE_SCORE[MatchSource.DICOM_RELATION],
                        coding=FHIRCoding(system=sys_uri, code=c_code, display=disp),
                        macro=f"{sys_uri}|{c_code}|{disp}",
                        properties=dict(rr.get("extra_props") or {}),
                    )
                )

        return _build_dicom_hit(
            row,
            score=1.0,
            match_sources=[MatchSource.EXACT_CODE],
            related=related,
        )

    async def find_related_concepts(
        self,
        vocabulary_id: str,
        code: str,
        *,
        direction: RelationDirection = RelationDirection.BOTH,
        include_shared_attributes: bool = True,
        valid_only: bool = True,
        min_shared_axes: int = 2,
        limit: int = 20,
        test_id: Optional[str] = None,
    ) -> List[RelatedConceptHit]:
        """Aggregate forward, reverse, and 2-hop shared-attribute related concepts for a seed code."""
        norm_test_id = normalize_test_id(test_id)
        per_branch_limit = max(limit * 2, 24)
        base_params: Dict[str, Any] = {
            "vocab": vocabulary_id.strip(),
            "code": code.strip(),
            "valid_only": valid_only,
            "limit": per_branch_limit,
            "test_id": norm_test_id,
        }

        deduped: Dict[str, RelatedConceptHit] = {}

        def _register(hit: RelatedConceptHit) -> None:
            existing = deduped.get(hit.id)
            if existing is None or hit.score > existing.score:
                deduped[hit.id] = hit

        # Launch Forward, Reverse, and 2-hop Shared-Attribute branches concurrently
        branch_tasks: List[Coroutine[Any, Any, List[Dict[str, Any]]]] = []
        branch_names: List[str] = []
        if direction in {RelationDirection.FORWARD, RelationDirection.BOTH}:
            branch_names.append("fwd")
            branch_tasks.append(self._execute_read(_RELATED_FORWARD_CYPHER, base_params))
        if direction in {RelationDirection.REVERSE, RelationDirection.BOTH}:
            branch_names.append("rev")
            branch_tasks.append(self._execute_read(_RELATED_REVERSE_CYPHER, base_params))

        shared_params: Dict[str, Any] = {}
        if include_shared_attributes:
            shared_params = {
                **base_params,
                "max_axis_degree": _MAX_SHARED_AXIS_DEGREE,
                "min_shared_axes": max(1, min_shared_axes),
            }
            branch_names.append("shared")
            branch_tasks.append(self._execute_read(_RELATED_SHARED_ATTRS_CYPHER, shared_params))

        branch_results: List[List[Dict[str, Any]]] = list(await asyncio.gather(*branch_tasks)) if branch_tasks else []
        by_branch: Dict[str, List[Dict[str, Any]]] = dict(zip(branch_names, branch_results))

        if "fwd" in by_branch:
            for row in by_branch["fwd"]:
                reason = _map_rel_type_to_reason(str(row["rel_type"]), RelationDirection.FORWARD)
                _register(self._row_to_related_hit(row, RelationDirection.FORWARD, reason))

        if "rev" in by_branch:
            for row in by_branch["rev"]:
                reason = _map_rel_type_to_reason(str(row["rel_type"]), RelationDirection.REVERSE)
                _register(self._row_to_related_hit(row, RelationDirection.REVERSE, reason))

        if include_shared_attributes:
            shared_rows: List[Dict[str, Any]] = by_branch.get("shared", [])
            if not shared_rows and min_shared_axes > 1:
                shared_params["min_shared_axes"] = 1
                shared_rows = await self._execute_read(_RELATED_SHARED_ATTRS_CYPHER, shared_params)

            for row in shared_rows:
                shared_count = int(row.get("shared_count") or 1)
                axes = [str(a) for a in (row.get("shared_axes") or []) if a]
                score = _RELATION_BASE_SCORE[MatchSource.SHARED_ATTRIBUTE] + min(shared_count, 5) * 0.04
                _register(
                    self._row_to_related_hit(
                        row,
                        RelationDirection.BOTH,
                        MatchSource.SHARED_ATTRIBUTE,
                        score_override=score,
                        relationship_id=f"shared_attributes({shared_count})",
                        shared_axes=axes,
                    )
                )

        ranked = sorted(
            deduped.values(),
            key=lambda item: (-item.score, item.coding.display.lower()),
        )
        return ranked[:limit]

    async def expand_descendants(
        self,
        vocabulary_id: str,
        code: str,
        *,
        max_depth: int = 2,
        valid_only: bool = True,
        limit: int = 100,
        test_id: Optional[str] = None,
    ) -> List[SearchHit]:
        """Expand valid ``[:IS_A*1..max_depth]`` subtypes beneath a clinical root concept (FHIR ``$expand``)."""
        bounded_depth = max(1, min(int(max_depth), 8))
        norm_test_id = normalize_test_id(test_id)
        query = _EXPAND_DESCENDANTS_CYPHER_TEMPLATE.format(max_depth=bounded_depth)
        rows = await self._execute_read(
            query,
            {
                "vocab": vocabulary_id.strip(),
                "code": code.strip(),
                "valid_only": valid_only,
                "limit": limit,
                "test_id": norm_test_id,
            },
        )
        hits: List[SearchHit] = []
        for row in rows:
            depth = int(row.get("depth") or 1)
            score = max(0.1, round(1.0 - (depth - 1) * 0.1, 4))
            hits.append(
                _build_concept_hit(
                    row,
                    score=score,
                    match_sources=[MatchSource.IS_A_CHILD],
                )
            )
        return hits

    async def crosswalk(
        self,
        vocabulary_id: str,
        code: str,
        *,
        target_vocabularies: Optional[Sequence[str]] = None,
        max_hops: int = 2,
        limit: int = 25,
        test_id: Optional[str] = None,
    ) -> List[RelatedConceptHit]:
        """Translate a concept across code systems via direct and 2-hop ``[:MAPS_TO]`` paths."""
        norm_test_id = normalize_test_id(test_id)
        target_vocabs = [v.strip() for v in target_vocabularies if v and v.strip()] if target_vocabularies else None
        rows = await self._execute_read(
            _CROSSWALK_CYPHER,
            {
                "vocab": vocabulary_id.strip(),
                "code": code.strip(),
                "target_vocabs": target_vocabs,
                "max_hops": max(1, min(int(max_hops), 2)),
                "limit": limit,
                "test_id": norm_test_id,
            },
        )
        deduped: Dict[str, RelatedConceptHit] = {}
        for row in rows:
            hops = int(row.get("hops") or 1)
            direction = RelationDirection(str(row.get("direction") or "forward"))
            reason = MatchSource(str(row.get("reason") or MatchSource.MAPS_TO.value))
            score = 0.98 if hops == 1 else 0.80
            hit = self._row_to_related_hit(row, direction, reason, score_override=score)
            existing = deduped.get(hit.id)
            if existing is None or hit.score > existing.score:
                deduped[hit.id] = hit
        return sorted(deduped.values(), key=lambda item: (-item.score, item.coding.code))[:limit]

    async def subsumes(
        self,
        ancestor_vocabulary: str,
        ancestor_code: str,
        descendant_vocabulary: str,
        descendant_code: str,
        *,
        max_depth: int = 10,
        test_id: Optional[str] = None,
    ) -> SubsumptionOutcome:
        """Evaluate FHIR Terminology Service ``$subsumes`` between two clinical concepts."""
        bounded_depth = max(1, min(int(max_depth), 15))
        norm_test_id = normalize_test_id(test_id)
        query = _SUBSUMES_CYPHER_TEMPLATE.format(max_depth=bounded_depth)
        rows = await self._execute_read(
            query,
            {
                "a_vocab": ancestor_vocabulary.strip(),
                "a_code": ancestor_code.strip(),
                "b_vocab": descendant_vocabulary.strip(),
                "b_code": descendant_code.strip(),
                "test_id": norm_test_id,
            },
        )
        if not rows:
            return "not-subsumed"
        row = rows[0]
        if row.get("is_equivalent"):
            return "equivalent"
        if row.get("a_subsumes_b"):
            return "subsumes"
        if row.get("b_subsumes_a"):
            return "subsumed-by"
        return "not-subsumed"

    async def inspect_entity(
        self,
        *,
        node_id: Optional[str] = None,
        entity_type: Optional[SearchEntityType | str] = None,
        vocabulary_id: Optional[str] = None,
        code: Optional[str] = None,
        related_limit: int = 40,
        test_id: Optional[str] = None,
    ) -> Optional[EntityNeighborhood]:
        """Resolve a Clinical Concept or DICOM entity with its 1-hop/2-hop neighborhood and Graph-UI descriptors."""
        norm_test_id = normalize_test_id(test_id)
        parsed_et: Optional[SearchEntityType] = None
        if entity_type is not None:
            if isinstance(entity_type, SearchEntityType):
                parsed_et = entity_type
            elif str(entity_type).strip():
                try:
                    parsed_et = SearchEntityType(str(entity_type).strip())
                except ValueError:
                    parsed_et = None

        seed: Optional[SearchHit] = None

        # 1) Direct deterministic UUIDv5 lookup when node_id is supplied
        if node_id and str(node_id).strip():
            clean_id = str(node_id).strip()
            if parsed_et in (None, SearchEntityType.CONCEPT):
                c_rows = await self._execute_read(
                    _LOOKUP_CONCEPT_BY_ID_CYPHER,
                    {"node_id": clean_id, "test_id": norm_test_id},
                )
                if c_rows:
                    c_row = c_rows[0]
                    rels = await self.find_related_concepts(
                        str(c_row["vocabulary_id"]),
                        str(c_row["code"]),
                        direction=RelationDirection.BOTH,
                        include_shared_attributes=True,
                        limit=related_limit,
                        test_id=norm_test_id,
                    )
                    seed = _build_concept_hit(
                        c_row,
                        score=1.0,
                        match_sources=[MatchSource.EXACT_CODE],
                        related=rels,
                    )

            if seed is None and (parsed_et is None or parsed_et in DICOM_ENTITY_TYPES):
                d_rows = await self._execute_read(
                    _LOOKUP_DICOM_BY_ID_CYPHER,
                    {"node_id": clean_id, "test_id": norm_test_id},
                )
                if d_rows:
                    seed = await self._hydrate_dicom_inspection_row(
                        d_rows[0],
                        related_limit=related_limit,
                        test_id=norm_test_id,
                    )

        # 2) Fallback lookup by (entity_type, vocabulary_id, code)
        if seed is None and code and str(code).strip():
            clean_code = str(code).strip()
            if vocabulary_id and str(vocabulary_id).strip() and parsed_et in (None, SearchEntityType.CONCEPT):
                seed = await self.lookup_code(
                    str(vocabulary_id).strip(),
                    clean_code,
                    include_related=True,
                    related_direction=RelationDirection.BOTH,
                    include_shared_attributes=True,
                    related_limit=related_limit,
                    test_id=norm_test_id,
                )

            if seed is None and parsed_et in (None, SearchEntityType.DICOM_ELEMENT, SearchEntityType.DICOM_SOP_CLASS):
                elem_or_sop = await self.lookup_dicom(
                    clean_code,
                    include_related=True,
                    related_limit=related_limit,
                    test_id=norm_test_id,
                )
                if elem_or_sop is not None:
                    if elem_or_sop.entity_type == SearchEntityType.DICOM_SOP_CLASS and not elem_or_sop.related:
                        elem_or_sop.related = await self._fetch_dicom_structure_relations(
                            elem_or_sop.id,
                            limit=related_limit,
                            test_id=norm_test_id,
                        )
                    seed = elem_or_sop

            if seed is None and (parsed_et is None or parsed_et in DICOM_ENTITY_TYPES):
                target_labels = (
                    [parsed_et.value]
                    if parsed_et in DICOM_ENTITY_TYPES
                    else [et.value for et in sorted(DICOM_ENTITY_TYPES, key=lambda x: x.value)]
                )
                s_rows = await self._execute_read(
                    _LOOKUP_DICOM_STRUCTURE_BY_CODE_CYPHER,
                    {"labels": target_labels, "code": clean_code, "test_id": norm_test_id},
                )
                if s_rows:
                    seed = await self._hydrate_dicom_inspection_row(
                        s_rows[0],
                        related_limit=related_limit,
                        test_id=norm_test_id,
                    )

        if seed is None:
            return None

        return self._build_entity_neighborhood(seed)

    def inspect_entity_sync(self, **kwargs: Any) -> Optional[EntityNeighborhood]:
        """Synchronous convenience wrapper around ``inspect_entity``."""
        return _run_coro_sync(self.inspect_entity(**kwargs))

    async def _hydrate_dicom_inspection_row(
        self,
        row: Dict[str, Any],
        *,
        related_limit: int,
        test_id: Optional[str],
    ) -> SearchHit:
        et = SearchEntityType(str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value))
        node_id = str(row["id"])
        if et == SearchEntityType.DICOM_ELEMENT:
            rel_rows = await self._execute_read(
                _DICOM_ELEMENT_RELATED_CYPHER,
                {"node_id": node_id, "limit": related_limit, "test_id": test_id},
            )
            related = [self._dicom_rel_row_to_hit(rr) for rr in rel_rows]
        else:
            related = await self._fetch_dicom_structure_relations(
                node_id,
                limit=related_limit,
                test_id=test_id,
            )
        return _build_dicom_hit(
            row,
            score=1.0,
            match_sources=[MatchSource.EXACT_CODE],
            related=related,
        )

    async def _fetch_dicom_structure_relations(
        self,
        node_id: str,
        *,
        limit: int,
        test_id: Optional[str],
    ) -> List[RelatedConceptHit]:
        rel_rows = await self._execute_read(
            _DICOM_STRUCTURE_RELATED_CYPHER,
            {"node_id": node_id, "limit": limit, "test_id": test_id},
        )
        return [self._dicom_rel_row_to_hit(rr) for rr in rel_rows]

    @staticmethod
    def _dicom_rel_row_to_hit(rr: Dict[str, Any]) -> RelatedConceptHit:
        sys_uri = str(rr.get("system_uri") or "")
        c_code = str(rr.get("code") or "")
        disp = str(rr.get("display") or "")
        clean_props = {k: v for k, v in dict(rr.get("extra_props") or {}).items() if v is not None}
        return RelatedConceptHit(
            id=str(rr["id"]),
            entity_type=SearchEntityType(str(rr["entity_type"])),
            direction=RelationDirection(str(rr["direction"])),
            relation_reason=MatchSource.DICOM_RELATION,
            relationship_id=str(rr.get("relationship_id") or ""),
            score=_RELATION_BASE_SCORE[MatchSource.DICOM_RELATION],
            coding=FHIRCoding(system=sys_uri, code=c_code, display=disp),
            macro=f"{sys_uri}|{c_code}|{disp}",
            properties=clean_props,
        )

    @staticmethod
    def _build_entity_neighborhood(seed: SearchHit) -> EntityNeighborhood:
        seed_vocab = str(seed.properties["vocabulary"]) if seed.properties.get("vocabulary") else None
        seed_url = build_drilldown_url(
            node_id=seed.id,
            entity_type=seed.entity_type,
            vocabulary=seed_vocab,
            code=seed.coding.code,
        )
        nodes_by_id: Dict[str, GraphNodeView] = {
            seed.id: GraphNodeView(
                id=seed.id,
                entity_type=seed.entity_type,
                code=seed.coding.code,
                display=seed.coding.display,
                system=seed.coding.system or None,
                vocabulary=seed_vocab,
                is_seed=True,
                drilldown_url=seed_url,
                macro=seed.macro,
                properties=dict(seed.properties),
            )
        }
        edges: List[GraphEdgeView] = []
        seen_edge_ids: Dict[str, int] = {}

        for rel in seed.related:
            rel_vocab = str(rel.properties["vocabulary"]) if rel.properties.get("vocabulary") else None
            rel_url = build_drilldown_url(
                node_id=rel.id,
                entity_type=rel.entity_type,
                vocabulary=rel_vocab,
                code=rel.coding.code,
            )
            if rel.id not in nodes_by_id:
                nodes_by_id[rel.id] = GraphNodeView(
                    id=rel.id,
                    entity_type=rel.entity_type,
                    code=rel.coding.code,
                    display=rel.coding.display,
                    system=rel.coding.system or None,
                    vocabulary=rel_vocab,
                    is_seed=False,
                    drilldown_url=rel_url,
                    macro=rel.macro,
                    properties=dict(rel.properties),
                )
            if rel.direction == RelationDirection.REVERSE:
                src_id, dst_id = rel.id, seed.id
            else:
                src_id, dst_id = seed.id, rel.id
            edge_props: Dict[str, Any] = {}
            for key in (
                "requirement_type",
                "path",
                "usage",
                "information_entity",
                "module_type",
                "equivalence",
                "hops",
            ):
                if rel.properties.get(key) is not None:
                    edge_props[key] = rel.properties[key]
            if rel.shared_axes:
                edge_props["shared_axes"] = list(rel.shared_axes)
            predicate = rel.relationship_id or rel.relation_reason.value
            base_edge_id = f"{src_id}|{predicate}|{dst_id}"
            path_val = edge_props.get("path")
            if path_val:
                base_edge_id = f"{base_edge_id}|{path_val}"
            occ = seen_edge_ids.get(base_edge_id, 0)
            seen_edge_ids[base_edge_id] = occ + 1
            edge_id = base_edge_id if occ == 0 else f"{base_edge_id}#{occ}"
            edges.append(
                GraphEdgeView(
                    id=edge_id,
                    source_id=src_id,
                    target_id=dst_id,
                    predicate=predicate,
                    category=rel.relation_reason,
                    direction=rel.direction,
                    properties=edge_props,
                )
            )

        return EntityNeighborhood(
            seed=seed,
            drilldown_url=seed_url,
            nodes=list(nodes_by_id.values()),
            edges=edges,
        )

    # -------------------------------------------------------------------------
    # Internal Routing & Hybrid Search Helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _resolve_entity_types(
        explicit: Optional[List[SearchEntityType]],
        nlu: NLUParseResult,
    ) -> List[SearchEntityType]:
        if explicit is not None:
            if nlu.inferred_entity_types:
                explicit_set = set(explicit)
                narrowed = [et for et in nlu.inferred_entity_types if et in explicit_set]
                if (
                    narrowed
                    and len(narrowed) < len(explicit_set)
                    and (
                        DICOM_ENTITY_TYPES.issubset(explicit_set)
                        or (SearchEntityType.CONCEPT in explicit_set and len(explicit_set) > 2)
                    )
                ):
                    return narrowed
            return explicit
        if nlu.inferred_entity_types:
            return list(nlu.inferred_entity_types)
        return sorted(DEFAULT_UNIFIED_ENTITY_TYPES, key=lambda et: et.value)

    @staticmethod
    def _resolve_primary_discovery_phrase(*, query: str, nlu: NLUParseResult) -> str:
        """Resolve the primary discovery phrase without waiting on LLM phrase synthesis."""
        if nlu.rewritten_query is not None:
            return nlu.rewritten_query.strip()
        if nlu.extracted_codes and all(e.resolved is False for e in nlu.extracted_codes):
            # Guardrail: never send unresolved raw code numbers into lexical/vector discovery
            return ""
        if nlu.extracted_codes:
            rewritten = ClinicalNLUService._rewrite_query_with_resolutions(
                " ".join(query.strip().split()),
                nlu.extracted_codes,
            )
            return rewritten.strip()
        return (nlu.normalized_query or query).strip()

    async def _lookup_deterministic_codes(
        self,
        extracted_codes: Sequence[ExtractedCodeEntity],
        *,
        include_related: bool,
        related_direction: RelationDirection,
        include_shared_attributes: bool,
        related_limit: int,
        test_id: Optional[str],
        warnings: List[str],
    ) -> Dict[str, SearchHit]:
        """Resolve exact deterministic hits for extracted clinical/DICOM codes concurrently."""
        eligible = [ent for ent in extracted_codes if ent.is_schema_loaded is not False and ent.resolved is not False]
        if not eligible:
            return {}

        async def _lookup_one(entity: ExtractedCodeEntity) -> Optional[SearchHit]:
            if entity.vocabulary_id in {"DICOM_TAG", "DICOM_UID"}:
                return await self.lookup_dicom(
                    entity.code,
                    include_related=include_related,
                    related_limit=related_limit,
                    test_id=test_id,
                )
            return await self.lookup_code(
                entity.vocabulary_id,
                entity.code,
                include_related=include_related,
                related_direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                related_limit=related_limit,
                test_id=test_id,
            )

        results = await asyncio.gather(*(_lookup_one(ent) for ent in eligible))
        deterministic_by_id: Dict[str, SearchHit] = {}
        for entity, hit in zip(eligible, results):
            if hit is not None:
                entity.resolved = True
                entity.resolved_display = hit.coding.display
                deterministic_by_id.setdefault(hit.id, hit)
            else:
                entity.resolved = False
                label = entity.raw_span or f"{entity.vocabulary_id} {entity.code}"
                msg = f"Code '{label}' was not found in the active dictionary database and was skipped."
                if msg not in warnings:
                    warnings.append(msg)
        return deterministic_by_id

    @staticmethod
    def _build_weighted_discovery_phrases(
        *,
        query: str,
        nlu: NLUParseResult,
        has_deterministic: bool,
    ) -> List[Tuple[str, float, float, Tuple[MatchSource, ...]]]:
        """Build ``(phrase_text, weight, cap, extra_sources)`` tuples for multi-phrase discovery."""
        if nlu.rewritten_query is not None:
            primary = nlu.rewritten_query.strip()
        elif nlu.extracted_codes and all(e.resolved is False for e in nlu.extracted_codes):
            # Guardrail: never send unresolved raw code numbers into lexical/vector discovery
            primary = ""
        elif nlu.extracted_codes:
            rewritten = ClinicalNLUService._rewrite_query_with_resolutions(
                " ".join(query.strip().split()),
                nlu.extracted_codes,
            )
            primary = rewritten.strip()
        else:
            primary = (nlu.normalized_query or query).strip()

        phrases: List[Tuple[str, float, float, Tuple[MatchSource, ...]]] = []
        seen_lower: Set[str] = set()

        if primary:
            t2_weight = _REWRITTEN_DISCOUNT_WITH_EXACT if has_deterministic else 1.0
            t2_cap = _REWRITTEN_CAP_WITH_EXACT if has_deterministic else 1.0
            phrases.append((primary, t2_weight, t2_cap, ()))
            seen_lower.add(primary.lower())

        for alt in nlu.synthesized_phrases:
            clean_alt = " ".join(alt.strip().split())
            if not clean_alt or clean_alt.lower() in seen_lower:
                continue
            seen_lower.add(clean_alt.lower())
            phrases.append(
                (
                    clean_alt,
                    _SYNTHESIZED_PHRASE_DISCOUNT,
                    _SYNTHESIZED_PHRASE_CAP,
                    (MatchSource.LLM_EXPANSION,),
                )
            )
        return phrases

    @staticmethod
    def _aggregate_phrase_batches(
        *,
        phrase_batches: Sequence[Tuple[float, float, Tuple[MatchSource, ...], Sequence[SearchHit]]],
        deterministic_ids: Set[str],
        has_deterministic: bool,
        limit: int,
    ) -> List[SearchHit]:
        best_hit_by_id: Dict[str, SearchHit] = {}
        max_weighted_by_id: Dict[str, float] = {}
        max_cap_by_id: Dict[str, float] = {}
        phrase_hits_count: Dict[str, int] = {}
        merged_sources_by_id: Dict[str, Set[MatchSource]] = {}
        best_lex_by_id: Dict[str, float] = {}
        best_vec_by_id: Dict[str, float] = {}

        for weight, cap, extra_sources, phrase_results in phrase_batches:
            seen_in_this_phrase: Set[str] = set()
            for hit in phrase_results:
                if hit.id in deterministic_ids:
                    continue

                discounted = min(cap, round(hit.score * weight, 4))
                if hit.id not in seen_in_this_phrase:
                    seen_in_this_phrase.add(hit.id)
                    phrase_hits_count[hit.id] = phrase_hits_count.get(hit.id, 0) + 1

                src_set = merged_sources_by_id.setdefault(hit.id, set())
                src_set.update(hit.match_sources)
                src_set.update(extra_sources)

                if hit.lexical_score is not None:
                    best_lex_by_id[hit.id] = max(best_lex_by_id.get(hit.id, 0.0), hit.lexical_score)
                if hit.vector_score is not None:
                    prev_vec = best_vec_by_id.get(hit.id)
                    best_vec_by_id[hit.id] = hit.vector_score if prev_vec is None else max(prev_vec, hit.vector_score)

                max_cap_by_id[hit.id] = max(max_cap_by_id.get(hit.id, 0.0), cap)
                if hit.id not in max_weighted_by_id or discounted > max_weighted_by_id[hit.id]:
                    max_weighted_by_id[hit.id] = discounted
                    best_hit_by_id[hit.id] = hit

        aggregated: List[SearchHit] = []
        for hid, base_hit in best_hit_by_id.items():
            overall_cap = _REWRITTEN_CAP_WITH_EXACT if has_deterministic else max_cap_by_id[hid]
            consensus_boost = _CONSENSUS_BOOST_PER_EXTRA_PHRASE * max(0, phrase_hits_count.get(hid, 1) - 1)
            final_score = round(min(overall_cap, max_weighted_by_id[hid] + consensus_boost), 4)
            ordered_sources = sorted(merged_sources_by_id[hid], key=lambda s: s.value)
            aggregated.append(
                base_hit.model_copy(
                    update={
                        "score": final_score,
                        "match_sources": ordered_sources,
                        "lexical_score": best_lex_by_id.get(hid),
                        "vector_score": best_vec_by_id.get(hid),
                    }
                )
            )

        aggregated.sort(key=lambda h: (-h.score, h.coding.display.lower()))
        return aggregated[:limit]

    async def _execute_two_wave_discovery(
        self,
        *,
        query: str,
        nlu: NLUParseResult,
        context_notes: Sequence[str],
        should_expand: bool,
        primary_phrase: str,
        deterministic_by_id: Dict[str, SearchHit],
        det_resolved_eagerly: bool,
        include_related: bool,
        related_direction: RelationDirection,
        include_shared_attributes: bool,
        related_limit: int,
        entity_types: Sequence[SearchEntityType],
        vocabularies: Optional[List[str]],
        domains: Optional[List[str]],
        valid_only: bool,
        standard_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
    ) -> List[SearchHit]:
        """Run Wave 1 (LLM + primary search/embed + exact lookups) then Wave 2 (synthesized phrases)."""
        clinical_requested = SearchEntityType.CONCEPT in entity_types
        dicom_labels = [et for et in entity_types if et in DICOM_ENTITY_TYPES]
        if not clinical_requested and not dicom_labels:
            if nlu.extracted_codes and not det_resolved_eagerly:
                det_warnings: List[str] = []
                det_res = await self._lookup_deterministic_codes(
                    nlu.extracted_codes,
                    include_related=include_related,
                    related_direction=related_direction,
                    include_shared_attributes=include_shared_attributes,
                    related_limit=related_limit,
                    test_id=test_id,
                    warnings=det_warnings,
                )
                deterministic_by_id.update(det_res)
                self._merge_warnings(warnings, det_warnings)
            return []

        per_phrase_limit = max(limit * 2, 15)
        phrase_vec_map: Dict[str, List[float]] = {}
        candidate_vec_cache: Dict[str, List[float]] = {}

        llm_warnings: List[str] = []
        det_warnings = []
        q1_warnings: List[str] = []
        d1_warnings: List[str] = []

        async def _noop_phrases() -> List[str]:
            return []

        async def _noop_det() -> Dict[str, SearchHit]:
            return {}

        async def _noop_vecs() -> Optional[List[List[float]]]:
            return None

        async def _primary_retrieve_and_embed() -> Tuple[
            Optional[Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]], Dict[str, int]]],
            Optional[Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]]]],
            bool,
        ]:
            if not primary_phrase:
                return None, None, False

            async def _fetch_primary_clinical() -> Optional[
                Tuple[
                    Dict[str, Dict[str, Any]],
                    Dict[str, float],
                    Dict[str, Set[MatchSource]],
                    Dict[str, int],
                    Dict[str, List[str]],
                ]
            ]:
                if not clinical_requested:
                    return None
                res = await self._retrieve_clinical_candidates(
                    query_text=primary_phrase,
                    vocabularies=vocabularies,
                    domains=domains,
                    valid_only=valid_only,
                    standard_only=standard_only,
                    limit=per_phrase_limit,
                    test_id=test_id,
                )
                if res is None:
                    return None
                cands, lex, srcs, conv = res
                attrs_by_id: Dict[str, List[str]] = {}
                if rerank_with_embeddings and cands:
                    attrs_by_id = await self._hydrate_clinical_attrs(list(cands.keys()), test_id=test_id)
                return cands, lex, srcs, conv, attrs_by_id

            async def _fetch_primary_dicom() -> Optional[
                Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]]]
            ]:
                if not dicom_labels:
                    return None
                return await self._retrieve_dicom_candidates(
                    query_text=primary_phrase,
                    entity_types=dicom_labels,
                    valid_only=valid_only,
                    rerank_with_embeddings=rerank_with_embeddings,
                    limit=per_phrase_limit,
                    test_id=test_id,
                )

            c_bundle, d_bundle = await asyncio.gather(_fetch_primary_clinical(), _fetch_primary_dicom())
            c_res = (c_bundle[0], c_bundle[1], c_bundle[2], c_bundle[3]) if c_bundle is not None else None
            docs_ok = False
            if rerank_with_embeddings:
                doc_ids: List[str] = []
                doc_texts: List[str] = []
                if c_bundle is not None:
                    cands, _, _, _, attrs_by_id = c_bundle
                    for cid, row in cands.items():
                        doc_ids.append(cid)
                        doc_texts.append(_build_candidate_embedding_text(row, attrs_by_id.get(cid, [])))
                if d_bundle is not None:
                    d_cands, _, _ = d_bundle
                    for nid, row in d_cands.items():
                        if nid not in candidate_vec_cache and nid not in doc_ids:
                            doc_ids.append(nid)
                            doc_texts.append(_build_dicom_candidate_embedding_text(row))
                if doc_texts:
                    doc_vecs = await self._safe_embed_texts(
                        doc_texts,
                        embedding_tag=embedding_tag,
                        warnings=d1_warnings,
                        task_type="RETRIEVAL_DOCUMENT",
                    )
                    if doc_vecs is not None and len(doc_vecs) == len(doc_ids):
                        for cid, cvec in zip(doc_ids, doc_vecs):
                            candidate_vec_cache[cid] = cvec
                        docs_ok = True
                else:
                    docs_ok = True
            return c_res, d_bundle, docs_ok

        llm_coro = (
            self.nlu_service.expand_phrases_async(
                seed_query=primary_phrase,
                raw_query=nlu.raw_query or query,
                normalized_query=nlu.normalized_query or query,
                context_notes=context_notes,
                max_phrases=self.settings.NLU_MAX_ALTERNATE_PHRASES,
                warnings=llm_warnings,
            )
            if should_expand and primary_phrase and isinstance(self.nlu_service, ClinicalNLUService)
            else _noop_phrases()
        )
        det_coro = (
            self._lookup_deterministic_codes(
                nlu.extracted_codes,
                include_related=include_related,
                related_direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                related_limit=related_limit,
                test_id=test_id,
                warnings=det_warnings,
            )
            if nlu.extracted_codes and not det_resolved_eagerly
            else _noop_det()
        )
        q1_coro = (
            self._safe_embed_texts(
                [primary_phrase],
                embedding_tag=embedding_tag,
                warnings=q1_warnings,
                task_type="RETRIEVAL_QUERY",
            )
            if rerank_with_embeddings and primary_phrase
            else _noop_vecs()
        )

        llm_phrases, det_res, q1_vecs, (w1_clinical, w1_dicom, w1_docs_ok) = await asyncio.gather(
            llm_coro,
            det_coro,
            q1_coro,
            _primary_retrieve_and_embed(),
        )

        self._merge_warnings(warnings, llm_warnings)
        self._merge_warnings(warnings, det_warnings)
        self._merge_warnings(warnings, q1_warnings)
        self._merge_warnings(warnings, d1_warnings)

        if det_res:
            deterministic_by_id.update(det_res)
        if should_expand and primary_phrase:
            nlu.synthesized_phrases = llm_phrases
        if primary_phrase and q1_vecs is not None and len(q1_vecs) == 1:
            phrase_vec_map[primary_phrase] = q1_vecs[0]

        seen_lower: Set[str] = {primary_phrase.lower()} if primary_phrase else set()
        synth_phrases: List[str] = []
        for alt in nlu.synthesized_phrases:
            clean_alt = " ".join(alt.strip().split())
            if not clean_alt or clean_alt.lower() in seen_lower:
                continue
            seen_lower.add(clean_alt.lower())
            synth_phrases.append(clean_alt)

        w2_clinical_list: List[Optional[_ClinicalPhraseResult]] = []
        w2_dicom_list: List[Optional[_DicomPhraseResult]] = []
        w2_docs_ok = False

        if synth_phrases:
            q2_warnings: List[str] = []
            d2_warnings: List[str] = []

            async def _fetch_w2_phrase(phrase: str) -> _PhraseBundle:
                c_task = (
                    self._retrieve_clinical_candidates(
                        query_text=phrase,
                        vocabularies=vocabularies,
                        domains=domains,
                        valid_only=valid_only,
                        standard_only=standard_only,
                        limit=per_phrase_limit,
                        test_id=test_id,
                    )
                    if clinical_requested
                    else None
                )
                d_task = (
                    self._retrieve_dicom_candidates(
                        query_text=phrase,
                        entity_types=dicom_labels,
                        valid_only=valid_only,
                        rerank_with_embeddings=rerank_with_embeddings,
                        limit=per_phrase_limit,
                        test_id=test_id,
                    )
                    if dicom_labels
                    else None
                )
                if c_task is not None and d_task is not None:
                    return await asyncio.gather(c_task, d_task)
                if c_task is not None:
                    return (await c_task, None)
                if d_task is not None:
                    return (None, await d_task)
                return (None, None)

            q2_coro = (
                self._safe_embed_texts(
                    synth_phrases,
                    embedding_tag=embedding_tag,
                    warnings=q2_warnings,
                    task_type="RETRIEVAL_QUERY",
                )
                if rerank_with_embeddings
                else _noop_vecs()
            )

            async def _fetch_all_w2_phrases() -> List[_PhraseBundle]:
                return list(await asyncio.gather(*(_fetch_w2_phrase(p) for p in synth_phrases)))

            q2_vecs, w2_phrase_bundles = await asyncio.gather(q2_coro, _fetch_all_w2_phrases())
            self._merge_warnings(warnings, q2_warnings)

            if q2_vecs is not None and len(q2_vecs) == len(synth_phrases):
                for p_txt, p_vec in zip(synth_phrases, q2_vecs):
                    phrase_vec_map[p_txt] = p_vec

            w2_clinical_list = [bundle[0] for bundle in w2_phrase_bundles]
            w2_dicom_list = [bundle[1] for bundle in w2_phrase_bundles]

            if rerank_with_embeddings:
                new_clinical_rows: Dict[str, Dict[str, Any]] = {}
                new_dicom_rows: Dict[str, Dict[str, Any]] = {}
                for c_res in w2_clinical_list:
                    if c_res is None:
                        continue
                    for cid, row in c_res[0].items():
                        if cid not in candidate_vec_cache and cid not in new_clinical_rows:
                            new_clinical_rows[cid] = row
                for d_res in w2_dicom_list:
                    if d_res is None:
                        continue
                    for nid, row in d_res[0].items():
                        if nid not in candidate_vec_cache and nid not in new_dicom_rows:
                            new_dicom_rows[nid] = row

                if new_clinical_rows or new_dicom_rows:
                    new_attrs = (
                        await self._hydrate_clinical_attrs(list(new_clinical_rows.keys()), test_id=test_id)
                        if new_clinical_rows
                        else {}
                    )
                    delta_ids: List[str] = []
                    delta_texts: List[str] = []
                    for cid, row in new_clinical_rows.items():
                        delta_ids.append(cid)
                        delta_texts.append(_build_candidate_embedding_text(row, new_attrs.get(cid, [])))
                    for nid, row in new_dicom_rows.items():
                        delta_ids.append(nid)
                        delta_texts.append(_build_dicom_candidate_embedding_text(row))

                    delta_vecs = await self._safe_embed_texts(
                        delta_texts,
                        embedding_tag=embedding_tag,
                        warnings=d2_warnings,
                        task_type="RETRIEVAL_DOCUMENT",
                    )
                    self._merge_warnings(warnings, d2_warnings)
                    if delta_vecs is not None and len(delta_vecs) == len(delta_ids):
                        for cid, cvec in zip(delta_ids, delta_vecs):
                            candidate_vec_cache[cid] = cvec
                        w2_docs_ok = True
                else:
                    w2_docs_ok = True

        deterministic_ids = set(deterministic_by_id.keys())
        has_deterministic = bool(deterministic_by_id)
        phrase_batches: List[Tuple[float, float, Tuple[MatchSource, ...], Sequence[SearchHit]]] = []

        if primary_phrase and (w1_clinical is not None or w1_dicom is not None):
            p_hits: List[SearchHit] = []
            p_vec = phrase_vec_map.get(primary_phrase)
            p_vec_ok = rerank_with_embeddings and w1_docs_ok and p_vec is not None
            if w1_clinical is not None:
                p_hits.extend(
                    self._score_clinical_candidates(
                        *w1_clinical,
                        query_vec=p_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=p_vec_ok,
                        limit=per_phrase_limit,
                    )
                )
            if w1_dicom is not None:
                p_hits.extend(
                    self._score_dicom_candidates(
                        primary_phrase,
                        *w1_dicom,
                        query_vec=p_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=p_vec_ok,
                        limit=per_phrase_limit,
                    )
                )
            t2_weight = _REWRITTEN_DISCOUNT_WITH_EXACT if has_deterministic else 1.0
            t2_cap = _REWRITTEN_CAP_WITH_EXACT if has_deterministic else 1.0
            phrase_batches.append((t2_weight, t2_cap, (), p_hits))

        for phrase, c_res, d_res in zip(synth_phrases, w2_clinical_list, w2_dicom_list):
            if c_res is None and d_res is None:
                continue
            s_hits: List[SearchHit] = []
            s_vec = phrase_vec_map.get(phrase)
            s_vec_ok = rerank_with_embeddings and w2_docs_ok and s_vec is not None
            if c_res is not None:
                s_hits.extend(
                    self._score_clinical_candidates(
                        *c_res,
                        query_vec=s_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=s_vec_ok,
                        limit=per_phrase_limit,
                    )
                )
            if d_res is not None:
                s_hits.extend(
                    self._score_dicom_candidates(
                        phrase,
                        *d_res,
                        query_vec=s_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=s_vec_ok,
                        limit=per_phrase_limit,
                    )
                )
            phrase_batches.append(
                (_SYNTHESIZED_PHRASE_DISCOUNT, _SYNTHESIZED_PHRASE_CAP, (MatchSource.LLM_EXPANSION,), s_hits)
            )

        if not phrase_batches:
            return []
        return self._aggregate_phrase_batches(
            phrase_batches=phrase_batches,
            deterministic_ids=deterministic_ids,
            has_deterministic=has_deterministic,
            limit=limit,
        )

    async def _execute_multi_phrase_discovery(
        self,
        *,
        weighted_phrases: Sequence[Tuple[str, float, float, Tuple[MatchSource, ...]]],
        deterministic_ids: Set[str],
        has_deterministic: bool,
        entity_types: Sequence[SearchEntityType],
        vocabularies: Optional[List[str]],
        domains: Optional[List[str]],
        valid_only: bool,
        standard_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
    ) -> List[SearchHit]:
        """Run Clinical + DICOM hybrid search concurrently across weighted phrases and aggregate."""
        if not weighted_phrases:
            return []

        clinical_requested = SearchEntityType.CONCEPT in entity_types
        dicom_labels = [et for et in entity_types if et in DICOM_ENTITY_TYPES]
        if not clinical_requested and not dicom_labels:
            return []

        per_phrase_limit = max(limit * 2, 15)
        phrase_texts = [p[0] for p in weighted_phrases]
        phrase_vec_map: Dict[str, List[float]] = {}
        candidate_vec_cache: Dict[str, List[float]] = {}

        async def _fetch_phrase(phrase_text: str) -> _PhraseBundle:
            c_coro = (
                self._retrieve_clinical_candidates(
                    query_text=phrase_text,
                    vocabularies=vocabularies,
                    domains=domains,
                    valid_only=valid_only,
                    standard_only=standard_only,
                    limit=per_phrase_limit,
                    test_id=test_id,
                )
                if clinical_requested
                else None
            )
            d_coro = (
                self._retrieve_dicom_candidates(
                    query_text=phrase_text,
                    entity_types=dicom_labels,
                    valid_only=valid_only,
                    rerank_with_embeddings=rerank_with_embeddings,
                    limit=per_phrase_limit,
                    test_id=test_id,
                )
                if dicom_labels
                else None
            )
            if c_coro is not None and d_coro is not None:
                return await asyncio.gather(c_coro, d_coro)
            if c_coro is not None:
                return (await c_coro, None)
            if d_coro is not None:
                return (None, await d_coro)
            return (None, None)

        async def _noop_vecs() -> Optional[List[List[float]]]:
            return None

        q_coro = (
            self._safe_embed_texts(
                phrase_texts,
                embedding_tag=embedding_tag,
                warnings=warnings,
                task_type="RETRIEVAL_QUERY",
            )
            if rerank_with_embeddings
            else _noop_vecs()
        )

        async def _fetch_all_phrases() -> List[_PhraseBundle]:
            return list(await asyncio.gather(*(_fetch_phrase(pt) for pt in phrase_texts)))

        q_vecs, phrase_bundles = await asyncio.gather(q_coro, _fetch_all_phrases())

        if q_vecs is not None and len(q_vecs) == len(phrase_texts):
            phrase_vec_map = {txt: vec for txt, vec in zip(phrase_texts, q_vecs)}

        docs_ok = False
        if rerank_with_embeddings:
            clinical_rows: Dict[str, Dict[str, Any]] = {}
            dicom_rows: Dict[str, Dict[str, Any]] = {}
            for c_res, d_res in phrase_bundles:
                if c_res is not None:
                    for cid, row in c_res[0].items():
                        clinical_rows.setdefault(cid, row)
                if d_res is not None:
                    for nid, row in d_res[0].items():
                        dicom_rows.setdefault(nid, row)
            if clinical_rows or dicom_rows:
                attrs_by_id = (
                    await self._hydrate_clinical_attrs(list(clinical_rows.keys()), test_id=test_id)
                    if clinical_rows
                    else {}
                )
                doc_ids: List[str] = []
                doc_texts: List[str] = []
                for cid, row in clinical_rows.items():
                    doc_ids.append(cid)
                    doc_texts.append(_build_candidate_embedding_text(row, attrs_by_id.get(cid, [])))
                for nid, row in dicom_rows.items():
                    if nid not in clinical_rows:
                        doc_ids.append(nid)
                        doc_texts.append(_build_dicom_candidate_embedding_text(row))
                doc_vecs = await self._safe_embed_texts(
                    doc_texts,
                    embedding_tag=embedding_tag,
                    warnings=warnings,
                    task_type="RETRIEVAL_DOCUMENT",
                )
                if doc_vecs is not None and len(doc_vecs) == len(doc_ids):
                    for cid, vec in zip(doc_ids, doc_vecs):
                        candidate_vec_cache[cid] = vec
                    docs_ok = True
            else:
                docs_ok = True

        phrase_batches: List[Tuple[float, float, Tuple[MatchSource, ...], Sequence[SearchHit]]] = []
        for (phrase_text, weight, cap, extra_sources), (c_res, d_res) in zip(weighted_phrases, phrase_bundles):
            q_vec = phrase_vec_map.get(phrase_text)
            vectors_ok = rerank_with_embeddings and docs_ok and q_vec is not None
            p_hits: List[SearchHit] = []
            if c_res is not None:
                p_hits.extend(
                    self._score_clinical_candidates(
                        *c_res,
                        query_vec=q_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=vectors_ok,
                        limit=per_phrase_limit,
                    )
                )
            if d_res is not None:
                p_hits.extend(
                    self._score_dicom_candidates(
                        phrase_text,
                        *d_res,
                        query_vec=q_vec,
                        candidate_vec_cache=candidate_vec_cache,
                        vectors_allowed=vectors_ok,
                        limit=per_phrase_limit,
                    )
                )
            phrase_batches.append((weight, cap, extra_sources, p_hits))

        return self._aggregate_phrase_batches(
            phrase_batches=phrase_batches,
            deterministic_ids=deterministic_ids,
            has_deterministic=has_deterministic,
            limit=limit,
        )

    async def _handle_single_code_intent_entity(
        self,
        entity: ExtractedCodeEntity,
        *,
        nlu: NLUParseResult,
        include_related: bool,
        related_direction: RelationDirection,
        related_limit: int,
        include_shared_attributes: bool,
        valid_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
    ) -> List[SearchHit]:
        if entity.vocabulary_id in {"DICOM_TAG", "DICOM_UID"}:
            want_related = include_related or nlu.intent == NLUIntent.RELATED_LOOKUP
            hit = await self.lookup_dicom(
                entity.code,
                include_related=want_related,
                related_limit=related_limit,
                test_id=test_id,
            )
            return [hit] if hit is not None else []

        if nlu.intent == NLUIntent.EXACT_LOOKUP:
            hit = await self.lookup_code(
                entity.vocabulary_id,
                entity.code,
                include_related=include_related,
                related_direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                related_limit=related_limit,
                test_id=test_id,
            )
            return [hit] if hit is not None else []

        if nlu.intent == NLUIntent.RELATED_LOOKUP:
            seed = await self.lookup_code(
                entity.vocabulary_id,
                entity.code,
                resolve_deprecated=False,
                include_related=False,
                test_id=test_id,
            )
            if seed is None:
                return []
            resolved_vocab = str(seed.properties.get("vocabulary") or entity.vocabulary_id)
            related = await self.find_related_concepts(
                resolved_vocab,
                seed.coding.code,
                direction=related_direction,
                include_shared_attributes=include_shared_attributes,
                valid_only=valid_only,
                limit=max(related_limit, limit),
                test_id=test_id,
            )
            if nlu.modifier_text and related and rerank_with_embeddings:
                related = await self._rerank_related_with_embeddings(
                    modifier_text=nlu.modifier_text,
                    related=related,
                    embedding_tag=embedding_tag,
                    warnings=warnings,
                )
            seed.related = related[:related_limit]
            return [seed]

        if nlu.intent == NLUIntent.CROSSWALK:
            seed = await self.lookup_code(
                entity.vocabulary_id,
                entity.code,
                resolve_deprecated=False,
                include_related=False,
                test_id=test_id,
            )
            if seed is None:
                return []
            resolved_vocab = str(seed.properties.get("vocabulary") or entity.vocabulary_id)
            mapped = await self.crosswalk(
                resolved_vocab,
                seed.coding.code,
                target_vocabularies=nlu.target_vocabularies or None,
                limit=max(related_limit, limit),
                test_id=test_id,
            )
            seed.related = mapped[:related_limit]
            return [seed]

        if nlu.intent == NLUIntent.EXPAND_SUBTYPES:
            seed = await self.lookup_code(
                entity.vocabulary_id,
                entity.code,
                resolve_deprecated=False,
                include_related=False,
                test_id=test_id,
            )
            resolved_vocab = (
                str(seed.properties.get("vocabulary") or entity.vocabulary_id)
                if seed is not None
                else entity.vocabulary_id
            )
            resolved_code = seed.coding.code if seed is not None else entity.code
            descendants = await self.expand_descendants(
                resolved_vocab,
                resolved_code,
                max_depth=2,
                valid_only=valid_only,
                limit=max(limit - (1 if seed is not None else 0), 1),
                test_id=test_id,
            )
            return ([seed] if seed is not None else []) + descendants

        return []

    async def _handle_code_intent(
        self,
        *,
        nlu: NLUParseResult,
        include_related: bool,
        related_direction: RelationDirection,
        related_limit: int,
        include_shared_attributes: bool,
        valid_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
    ) -> List[SearchHit]:
        eligible = [ent for ent in nlu.extracted_codes if ent.is_schema_loaded is not False]
        if not eligible:
            return []

        if len(eligible) == 1:
            entity_hits = await self._handle_single_code_intent_entity(
                eligible[0],
                nlu=nlu,
                include_related=include_related,
                related_direction=related_direction,
                related_limit=related_limit,
                include_shared_attributes=include_shared_attributes,
                valid_only=valid_only,
                rerank_with_embeddings=rerank_with_embeddings,
                embedding_tag=embedding_tag,
                limit=limit,
                test_id=test_id,
                warnings=warnings,
            )
            return entity_hits[:limit]

        per_entity_warnings: List[List[str]] = [[] for _ in eligible]
        batches = await asyncio.gather(
            *(
                self._handle_single_code_intent_entity(
                    entity,
                    nlu=nlu,
                    include_related=include_related,
                    related_direction=related_direction,
                    related_limit=related_limit,
                    include_shared_attributes=include_shared_attributes,
                    valid_only=valid_only,
                    rerank_with_embeddings=rerank_with_embeddings,
                    embedding_tag=embedding_tag,
                    limit=limit,
                    test_id=test_id,
                    warnings=local_warnings,
                )
                for entity, local_warnings in zip(eligible, per_entity_warnings)
            )
        )
        for local_warnings in per_entity_warnings:
            self._merge_warnings(warnings, local_warnings)

        hits: List[SearchHit] = []
        for batch in batches:
            hits.extend(batch)
        return hits[:limit]

    async def _rerank_candidates_in_memory(
        self,
        *,
        query_text: str,
        candidates: Dict[str, Dict[str, Any]],
        candidate_text_fn: Callable[[str, Dict[str, Any]], str],
        embedding_tag: str,
        warnings: List[str],
        precomputed_query_vec: Optional[List[float]] = None,
        candidate_vec_cache: Optional[Dict[str, List[float]]] = None,
    ) -> Dict[str, float]:
        """Compute runtime vector cosine similarity scores in memory over a Lucene candidate pool."""
        if not candidates:
            return {}

        candidate_ids = list(candidates.keys())
        missing_ids = (
            [cid for cid in candidate_ids if cid not in candidate_vec_cache]
            if candidate_vec_cache is not None
            else candidate_ids
        )

        vector_scores: Dict[str, float] = {}
        if precomputed_query_vec is not None:
            q_vec: List[float] = precomputed_query_vec
            embed_ok = True
            if missing_ids:
                missing_texts = [candidate_text_fn(cid, candidates[cid]) for cid in missing_ids]
                missing_vecs = await self._safe_embed_texts(
                    missing_texts,
                    embedding_tag=embedding_tag,
                    warnings=warnings,
                    task_type="RETRIEVAL_DOCUMENT",
                )
                if missing_vecs is not None and len(missing_vecs) == len(missing_ids):
                    for cid, cvec in zip(missing_ids, missing_vecs):
                        if candidate_vec_cache is not None:
                            candidate_vec_cache[cid] = cvec
                        vector_scores[cid] = cosine_similarity(q_vec, cvec)
                else:
                    embed_ok = False
            if embed_ok and candidate_vec_cache is not None:
                for cid in candidate_ids:
                    if cid not in vector_scores and cid in candidate_vec_cache:
                        vector_scores[cid] = cosine_similarity(q_vec, candidate_vec_cache[cid])
        else:
            missing_texts = [candidate_text_fn(cid, candidates[cid]) for cid in missing_ids]
            if missing_texts:
                q_vecs, missing_vecs = await asyncio.gather(
                    self._safe_embed_texts(
                        [query_text],
                        embedding_tag=embedding_tag,
                        warnings=warnings,
                        task_type="RETRIEVAL_QUERY",
                    ),
                    self._safe_embed_texts(
                        missing_texts,
                        embedding_tag=embedding_tag,
                        warnings=warnings,
                        task_type="RETRIEVAL_DOCUMENT",
                    ),
                )
            else:
                q_vecs = await self._safe_embed_texts(
                    [query_text],
                    embedding_tag=embedding_tag,
                    warnings=warnings,
                    task_type="RETRIEVAL_QUERY",
                )
                missing_vecs = []

            if (
                q_vecs is not None
                and len(q_vecs) == 1
                and missing_vecs is not None
                and len(missing_vecs) == len(missing_ids)
            ):
                q_vec_single = q_vecs[0]
                for cid, cand_vec in zip(missing_ids, missing_vecs):
                    if candidate_vec_cache is not None:
                        candidate_vec_cache[cid] = cand_vec
                    vector_scores[cid] = cosine_similarity(q_vec_single, cand_vec)
                if candidate_vec_cache is not None:
                    for cid in candidate_ids:
                        if cid not in vector_scores and cid in candidate_vec_cache:
                            vector_scores[cid] = cosine_similarity(q_vec_single, candidate_vec_cache[cid])

        return vector_scores

    async def _retrieve_clinical_candidates(
        self,
        *,
        query_text: str,
        vocabularies: Optional[List[str]],
        domains: Optional[List[str]],
        valid_only: bool,
        standard_only: bool,
        limit: int,
        test_id: Optional[str],
    ) -> Optional[Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]], Dict[str, int]]]:
        lucene_query = build_lucene_query(query_text)
        if not lucene_query:
            return None

        candidate_limit = max(limit * 5, 40)
        index_limit = _compute_fulltext_index_limit(
            candidate_limit,
            has_filters=bool(vocabularies or domains or standard_only),
            test_id=test_id,
        )
        lexical_rows = await self._execute_read(
            _CONCEPT_FULLTEXT_CYPHER,
            {
                "lucene_query": lucene_query,
                "index_limit": index_limit,
                "vocabs": vocabularies,
                "domains": domains,
                "valid_only": valid_only,
                "standard_only": standard_only,
                "candidate_limit": candidate_limit,
                "test_id": test_id,
            },
        )
        if not lexical_rows:
            return None

        # Collect candidates and boost canonical 1-hop [:IS_A] parents of top Lucene hits
        candidates: Dict[str, Dict[str, Any]] = {}
        lexical_scores: Dict[str, float] = {}
        sources: Dict[str, Set[MatchSource]] = {}
        convergence_counts: Dict[str, int] = {}

        for row in lexical_rows:
            cid = str(row["id"])
            candidates[cid] = row
            lexical_scores[cid] = float(row.get("lexical_score") or 0.0)
            sources[cid] = {MatchSource.FULLTEXT}
            convergence_counts[cid] = 0

        top_seed_ids = [str(r["id"]) for r in lexical_rows[:15]]
        parent_rows = await self._execute_read(
            _CONCEPT_PARENT_CONVERGENCE_CYPHER,
            {
                "seed_ids": top_seed_ids,
                "vocabs": vocabularies,
                "domains": domains,
                "valid_only": valid_only,
                "standard_only": standard_only,
                "parent_limit": min(limit, 10),
                "test_id": test_id,
            },
        )
        for prow in parent_rows:
            pid = str(prow["id"])
            conv = int(prow.get("convergence") or 0)
            if pid not in candidates:
                candidates[pid] = prow
                lexical_scores[pid] = 0.0
                sources[pid] = {MatchSource.IS_A_PARENT}
            else:
                sources[pid].add(MatchSource.IS_A_PARENT)
            convergence_counts[pid] = max(convergence_counts.get(pid, 0), conv)

        return candidates, lexical_scores, sources, convergence_counts

    async def _hydrate_clinical_attrs(
        self,
        concept_ids: Sequence[str],
        *,
        test_id: Optional[str],
    ) -> Dict[str, List[str]]:
        if not concept_ids:
            return {}
        attr_rows = await self._execute_read(
            _HYDRATE_CONCEPT_ATTRS_CYPHER,
            {"concept_ids": list(concept_ids), "test_id": test_id},
        )
        return {str(r["id"]): [a for a in (r.get("attrs") or []) if a] for r in attr_rows}

    @staticmethod
    def _score_clinical_candidates(
        candidates: Dict[str, Dict[str, Any]],
        lexical_scores: Dict[str, float],
        sources: Dict[str, Set[MatchSource]],
        convergence_counts: Dict[str, int],
        *,
        query_vec: Optional[List[float]],
        candidate_vec_cache: Optional[Dict[str, List[float]]],
        vectors_allowed: bool,
        limit: int,
    ) -> List[SearchHit]:
        max_lex = max(lexical_scores.values(), default=1.0) or 1.0
        hits: List[SearchHit] = []
        for cid, row in candidates.items():
            raw_lex = lexical_scores.get(cid, 0.0)
            norm_lex = (raw_lex / max_lex) if max_lex > 0 else 0.0
            conv_boost = min(convergence_counts.get(cid, 0) / 3.0, 1.0)
            std_boost = 0.03 if row.get("standard_concept") == "S" else 0.0
            vec_score: Optional[float] = None
            if (
                vectors_allowed
                and query_vec is not None
                and candidate_vec_cache is not None
                and cid in candidate_vec_cache
            ):
                vec_score = cosine_similarity(query_vec, candidate_vec_cache[cid])

            row_sources = set(sources[cid])
            if vec_score is not None:
                row_sources.add(MatchSource.HYBRID)
                final_score = 0.62 * max(0.0, vec_score) + 0.25 * norm_lex + 0.10 * conv_boost + std_boost
            else:
                final_score = 0.72 * norm_lex + 0.25 * conv_boost + std_boost

            hits.append(
                _build_concept_hit(
                    row,
                    score=round(final_score, 4),
                    match_sources=sorted(row_sources, key=lambda s: s.value),
                    lexical_score=raw_lex if raw_lex > 0 else None,
                    vector_score=vec_score,
                )
            )

        hits.sort(key=lambda h: (-h.score, h.coding.display.lower()))
        return hits[:limit]

    async def _search_clinical(
        self,
        *,
        query_text: str,
        vocabularies: Optional[List[str]],
        domains: Optional[List[str]],
        valid_only: bool,
        standard_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
        precomputed_query_vec: Optional[List[float]] = None,
        candidate_vec_cache: Optional[Dict[str, List[float]]] = None,
    ) -> List[SearchHit]:
        retrieved = await self._retrieve_clinical_candidates(
            query_text=query_text,
            vocabularies=vocabularies,
            domains=domains,
            valid_only=valid_only,
            standard_only=standard_only,
            limit=limit,
            test_id=test_id,
        )
        if retrieved is None:
            return []
        candidates, lexical_scores, sources, convergence_counts = retrieved

        # Optionally rerank candidate pool on-the-fly with embedding-v1
        vector_scores: Dict[str, float] = {}
        if rerank_with_embeddings and candidates:
            candidate_ids = list(candidates.keys())
            missing_ids = (
                [cid for cid in candidate_ids if cid not in candidate_vec_cache]
                if candidate_vec_cache is not None
                else candidate_ids
            )
            attrs_by_id = await self._hydrate_clinical_attrs(missing_ids, test_id=test_id) if missing_ids else {}

            vector_scores = await self._rerank_candidates_in_memory(
                query_text=query_text,
                candidates=candidates,
                candidate_text_fn=lambda cid, row: _build_candidate_embedding_text(row, attrs_by_id.get(cid, [])),
                embedding_tag=embedding_tag,
                warnings=warnings,
                precomputed_query_vec=precomputed_query_vec,
                candidate_vec_cache=candidate_vec_cache,
            )
            for cid in vector_scores:
                sources[cid].add(MatchSource.HYBRID)

        # Compute final fused scores
        max_lex = max(lexical_scores.values(), default=1.0) or 1.0
        hits: List[SearchHit] = []
        for cid, row in candidates.items():
            raw_lex = lexical_scores.get(cid, 0.0)
            norm_lex = (raw_lex / max_lex) if max_lex > 0 else 0.0
            conv_boost = min(convergence_counts.get(cid, 0) / 3.0, 1.0)
            std_boost = 0.03 if row.get("standard_concept") == "S" else 0.0
            vec_score = vector_scores.get(cid)

            if vec_score is not None:
                final_score = 0.62 * max(0.0, vec_score) + 0.25 * norm_lex + 0.10 * conv_boost + std_boost
            else:
                final_score = 0.72 * norm_lex + 0.25 * conv_boost + std_boost

            hits.append(
                _build_concept_hit(
                    row,
                    score=round(final_score, 4),
                    match_sources=sorted(sources[cid], key=lambda s: s.value),
                    lexical_score=raw_lex if raw_lex > 0 else None,
                    vector_score=vec_score,
                )
            )

        hits.sort(key=lambda h: (-h.score, h.coding.display.lower()))
        return hits[:limit]

    async def _retrieve_dicom_candidates(
        self,
        *,
        query_text: str,
        entity_types: Sequence[SearchEntityType],
        valid_only: bool,
        rerank_with_embeddings: bool,
        limit: int,
        test_id: Optional[str],
    ) -> Optional[Tuple[Dict[str, Dict[str, Any]], Dict[str, float], Dict[str, Set[MatchSource]]]]:
        lucene_query = build_lucene_query(query_text)
        if not lucene_query:
            return None

        labels = [et.value for et in entity_types]
        fetch_limit = max(limit * 4, 30) if rerank_with_embeddings else max(limit * 3, 25)

        candidates: Dict[str, Dict[str, Any]] = {}
        lex_scores: Dict[str, float] = {}
        sources: Dict[str, Set[MatchSource]] = {}

        # 1) Concurrent lexical retrieval over DICOM Element + Structural full-text indexes
        elem_coro = None
        if SearchEntityType.DICOM_ELEMENT in entity_types:
            elem_index_limit = _compute_fulltext_index_limit(
                fetch_limit,
                test_id=test_id,
            )
            elem_coro = self._execute_read(
                _DICOM_ELEMENT_FULLTEXT_CYPHER,
                {
                    "lucene_query": lucene_query,
                    "index_limit": elem_index_limit,
                    "valid_only": valid_only,
                    "limit": fetch_limit,
                    "test_id": test_id,
                },
            )

        struct_coro = None
        struct_labels = [lbl for lbl in labels if lbl in _DICOM_STRUCTURAL_LABELS]
        if struct_labels:
            struct_lucene_query = build_dicom_structure_lucene_query(query_text) or lucene_query
            struct_index_limit = _compute_fulltext_index_limit(
                fetch_limit,
                has_filters=len(struct_labels) < len(_DICOM_STRUCTURAL_LABELS),
                test_id=test_id,
            )
            struct_coro = self._execute_read(
                _DICOM_STRUCTURE_FULLTEXT_CYPHER,
                {
                    "lucene_query": struct_lucene_query,
                    "index_limit": struct_index_limit,
                    "labels": struct_labels,
                    "limit": fetch_limit,
                    "test_id": test_id,
                },
            )

        if elem_coro is not None and struct_coro is not None:
            elem_rows, struct_rows = await asyncio.gather(elem_coro, struct_coro)
        elif elem_coro is not None:
            elem_rows, struct_rows = await elem_coro, []
        elif struct_coro is not None:
            elem_rows, struct_rows = [], await struct_coro
        else:
            elem_rows, struct_rows = [], []

        for row in elem_rows:
            nid = str(row["id"])
            candidates[nid] = row
            lex_scores[nid] = float(row.get("lexical_score") or 0.0)
            sources[nid] = {MatchSource.FULLTEXT}

        for row in struct_rows:
            nid = str(row["id"])
            candidates.setdefault(nid, row)
            lex_scores[nid] = max(lex_scores.get(nid, 0.0), float(row.get("lexical_score") or 0.0))
            sources.setdefault(nid, set()).add(MatchSource.FULLTEXT)

        if not candidates:
            return None
        return candidates, lex_scores, sources

    @staticmethod
    def _score_dicom_candidates(
        query_text: str,
        candidates: Dict[str, Dict[str, Any]],
        lex_scores: Dict[str, float],
        sources: Dict[str, Set[MatchSource]],
        *,
        query_vec: Optional[List[float]],
        candidate_vec_cache: Optional[Dict[str, List[float]]],
        vectors_allowed: bool,
        limit: int,
    ) -> List[SearchHit]:
        elem_max_lex = (
            max(
                (
                    lex_scores.get(nid, 0.0)
                    for nid, row in candidates.items()
                    if str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                    == SearchEntityType.DICOM_ELEMENT.value
                ),
                default=1.0,
            )
            or 1.0
        )
        struct_max_lex = (
            max(
                (
                    lex_scores.get(nid, 0.0)
                    for nid, row in candidates.items()
                    if str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                    != SearchEntityType.DICOM_ELEMENT.value
                ),
                default=1.0,
            )
            or 1.0
        )
        hits: List[SearchHit] = []
        for nid, row in candidates.items():
            raw_lex = lex_scores.get(nid, 0.0)
            v_score: Optional[float] = None
            if (
                vectors_allowed
                and query_vec is not None
                and candidate_vec_cache is not None
                and nid in candidate_vec_cache
            ):
                v_score = cosine_similarity(query_vec, candidate_vec_cache[nid])
            is_elem = (
                str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                == SearchEntityType.DICOM_ELEMENT.value
            )
            max_lex = elem_max_lex if is_elem else struct_max_lex
            norm_lex = (raw_lex / max_lex) if max_lex > 0 else 0.0

            name_bonus = _compute_dicom_name_match_bonus(query_text, row)

            row_sources = set(sources[nid])
            if v_score is not None:
                row_sources.add(MatchSource.HYBRID)
                score = min(0.99, 0.65 * max(0.0, v_score) + 0.35 * norm_lex + name_bonus)
            else:
                score = min(0.99, 0.72 * norm_lex + name_bonus)

            hits.append(
                _build_dicom_hit(
                    row,
                    score=round(score, 4),
                    match_sources=sorted(row_sources, key=lambda s: s.value),
                    lexical_score=raw_lex if raw_lex > 0 else None,
                    vector_score=v_score,
                )
            )

        hits.sort(key=lambda h: (-h.score, -(h.lexical_score or 0.0), h.coding.display.lower()))
        return hits[:limit]

    async def _search_dicom(
        self,
        *,
        query_text: str,
        entity_types: Sequence[SearchEntityType],
        valid_only: bool,
        rerank_with_embeddings: bool,
        embedding_tag: str,
        limit: int,
        test_id: Optional[str],
        warnings: List[str],
        precomputed_query_vec: Optional[List[float]] = None,
        candidate_vec_cache: Optional[Dict[str, List[float]]] = None,
    ) -> List[SearchHit]:
        retrieved = await self._retrieve_dicom_candidates(
            query_text=query_text,
            entity_types=entity_types,
            valid_only=valid_only,
            rerank_with_embeddings=rerank_with_embeddings,
            limit=limit,
            test_id=test_id,
        )
        if retrieved is None:
            return []
        candidates, lex_scores, sources = retrieved

        # 2) Runtime local in-memory vector reranking (shared with Clinical search)
        vec_scores: Dict[str, float] = {}
        if rerank_with_embeddings:
            vec_scores = await self._rerank_candidates_in_memory(
                query_text=query_text,
                candidates=candidates,
                candidate_text_fn=lambda _cid, row: _build_dicom_candidate_embedding_text(row),
                embedding_tag=embedding_tag,
                warnings=warnings,
                precomputed_query_vec=precomputed_query_vec,
                candidate_vec_cache=candidate_vec_cache,
            )
            for nid in vec_scores:
                sources[nid].add(MatchSource.HYBRID)

        elem_max_lex = (
            max(
                (
                    lex_scores.get(nid, 0.0)
                    for nid, row in candidates.items()
                    if str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                    == SearchEntityType.DICOM_ELEMENT.value
                ),
                default=1.0,
            )
            or 1.0
        )
        struct_max_lex = (
            max(
                (
                    lex_scores.get(nid, 0.0)
                    for nid, row in candidates.items()
                    if str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                    != SearchEntityType.DICOM_ELEMENT.value
                ),
                default=1.0,
            )
            or 1.0
        )
        hits: List[SearchHit] = []
        for nid, row in candidates.items():
            raw_lex = lex_scores.get(nid, 0.0)
            v_score = vec_scores.get(nid)
            is_elem = (
                str(row.get("entity_type") or SearchEntityType.DICOM_ELEMENT.value)
                == SearchEntityType.DICOM_ELEMENT.value
            )
            max_lex = elem_max_lex if is_elem else struct_max_lex
            norm_lex = (raw_lex / max_lex) if max_lex > 0 else 0.0

            name_bonus = _compute_dicom_name_match_bonus(query_text, row)

            # Scale score to [0, 1] comparable with Clinical hits
            if v_score is not None:
                score = min(0.99, 0.65 * max(0.0, v_score) + 0.35 * norm_lex + name_bonus)
            else:
                score = min(0.99, 0.72 * norm_lex + name_bonus)

            hits.append(
                _build_dicom_hit(
                    row,
                    score=round(score, 4),
                    match_sources=sorted(sources[nid], key=lambda s: s.value),
                    lexical_score=raw_lex if raw_lex > 0 else None,
                    vector_score=v_score,
                )
            )

        hits.sort(key=lambda h: (-h.score, -(h.lexical_score or 0.0), h.coding.display.lower()))
        return hits[:limit]

    async def _rerank_related_with_embeddings(
        self,
        *,
        modifier_text: str,
        related: List[RelatedConceptHit],
        embedding_tag: str,
        warnings: List[str],
    ) -> List[RelatedConceptHit]:
        texts = [
            f"{r.properties.get('vocabulary', '')} {r.properties.get('domain', '')}: {r.coding.display} "
            f"({r.relationship_id}) {' '.join(r.shared_axes)}".strip()
            for r in related
        ]
        if not related:
            return related
        q_vecs, cand_vecs = await asyncio.gather(
            self._safe_embed_texts(
                [modifier_text],
                embedding_tag=embedding_tag,
                warnings=warnings,
                task_type="RETRIEVAL_QUERY",
            ),
            self._safe_embed_texts(
                texts,
                embedding_tag=embedding_tag,
                warnings=warnings,
                task_type="RETRIEVAL_DOCUMENT",
            ),
        )
        if q_vecs is None or len(q_vecs) != 1 or cand_vecs is None or len(cand_vecs) != len(related):
            return related

        q_vec = q_vecs[0]
        reranked: List[RelatedConceptHit] = []
        for item, vec in zip(related, cand_vecs):
            sim = cosine_similarity(q_vec, vec)
            blended = round(0.70 * sim + 0.30 * item.score, 4)
            reranked.append(item.model_copy(update={"score": blended}))
        reranked.sort(key=lambda item: (-item.score, item.coding.display.lower()))
        return reranked

    async def _safe_embed_texts(
        self,
        texts: Sequence[str],
        *,
        embedding_tag: str,
        warnings: List[str],
        task_type: EmbeddingTaskType = "RETRIEVAL_DOCUMENT",
    ) -> Optional[List[List[float]]]:
        try:
            embed_cfg = await self.llm_config_service.get_llm_config_by_tag(
                embedding_tag,
                group_code=DEFAULT_GROUP_CODE,
            )
            if embed_cfg is None:
                msg = f"Embedding config '{embedding_tag}' not found; falling back to lexical/graph ranking."
                if msg not in warnings:
                    warnings.append(msg)
                return None
            if self._use_embedding_actor():
                return await search_actor_runtime.compute_vectors_async(
                    texts,
                    embed_cfg,
                    task_type=task_type,
                    embedding_cache=self.embedding_service.cache,
                    settings=self.settings,
                )
            return await self.embedding_service.compute_vectors(texts, embed_cfg, task_type=task_type)
        except Exception as exc:
            logger.warning("search_embedding_fallback", tag=embedding_tag, error=str(exc))
            msg = f"Embedding provider unavailable ({exc.__class__.__name__}); falling back to lexical/graph ranking."
            if msg not in warnings:
                warnings.append(msg)
            return None

    async def _attach_related_to_hits(
        self,
        hits: Sequence[SearchHit],
        *,
        direction: RelationDirection,
        include_shared_attributes: bool,
        valid_only: bool,
        related_limit: int,
        test_id: Optional[str],
    ) -> None:
        targets = [
            hit
            for hit in hits
            if not hit.related
            and (
                (hit.entity_type == SearchEntityType.CONCEPT and hit.properties.get("vocabulary"))
                or hit.entity_type == SearchEntityType.DICOM_ELEMENT
            )
        ]
        if not targets:
            return

        sem = asyncio.Semaphore(8)

        async def _attach_one(hit: SearchHit) -> None:
            async with sem:
                if hit.entity_type == SearchEntityType.CONCEPT and hit.properties.get("vocabulary"):
                    hit.related = await self.find_related_concepts(
                        str(hit.properties["vocabulary"]),
                        hit.coding.code,
                        direction=direction,
                        include_shared_attributes=include_shared_attributes,
                        valid_only=valid_only,
                        limit=related_limit,
                        test_id=test_id,
                    )
                elif hit.entity_type == SearchEntityType.DICOM_ELEMENT:
                    refreshed = await self.lookup_dicom(
                        hit.coding.code,
                        include_related=True,
                        related_limit=related_limit,
                        test_id=test_id,
                    )
                    if refreshed is not None:
                        hit.related = refreshed.related

        await asyncio.gather(*(_attach_one(hit) for hit in targets))

    @staticmethod
    def _row_to_related_hit(
        row: Dict[str, Any],
        direction: RelationDirection,
        reason: MatchSource,
        *,
        score_override: Optional[float] = None,
        relationship_id: Optional[str] = None,
        shared_axes: Optional[List[str]] = None,
    ) -> RelatedConceptHit:
        system_uri = str(row.get("system_uri") or "")
        code = str(row.get("code") or "")
        display = str(row.get("display") or "")
        macro = str(row.get("coding_macro") or f"{system_uri}|{code}|{display}")
        props: Dict[str, Any] = {
            "vocabulary": row.get("vocabulary_id"),
            "domain": row.get("domain_id"),
            "concept_class": row.get("concept_class_id"),
            "standard": row.get("standard_concept"),
            "deprecated": row.get("invalid_reason") is not None,
        }
        if row.get("equivalence"):
            props["equivalence"] = row["equivalence"]
        if row.get("hops") is not None:
            props["hops"] = row["hops"]
        return RelatedConceptHit(
            id=str(row["id"]),
            entity_type=SearchEntityType.CONCEPT,
            direction=direction,
            relation_reason=reason,
            relationship_id=relationship_id or str(row.get("relationship_id") or reason.value),
            shared_axes=shared_axes or [],
            score=score_override if score_override is not None else _RELATION_BASE_SCORE.get(reason, 0.70),
            coding=FHIRCoding(system=system_uri, code=code, display=display),
            macro=macro,
            properties={k: v for k, v in props.items() if v is not None},
        )


search_service = SearchService()

__all__ = [
    "SearchService",
    "build_dicom_structure_lucene_query",
    "build_lucene_query",
    "cosine_similarity",
    "escape_lucene_term",
    "search_service",
]
