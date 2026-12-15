"""Pydantic message models for GoSmart DS Pykka actor communication."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from gosmart_dictionary_service.model.clinical.constants import ClinicalIngestionProfile
from gosmart_dictionary_service.model.embedding import EmbeddingTaskType
from gosmart_dictionary_service.model.llm_config import LLM_Config


class DicomIngestMessage(BaseModel):
    """Validated message payload for ``DicomIngestionActor`` ingestion requests."""

    type: Literal["INGEST_DICOM"] = Field(default="INGEST_DICOM", description="Actor message discriminator")
    source_dir: str = Field(
        default="./data-source/dicom",
        min_length=1,
        description="Directory containing Innolitics DICOM standard JSON files",
    )
    batch_size: int = Field(default=1000, gt=0, description="Neo4j UNWIND MERGE batch size")
    acted_by: str = Field(default="dicom_ingestor", description="Audit actor identifier")
    test_id: Optional[str] = Field(default=None, description="Optional test isolation identifier")
    dictionary_version: Optional[str] = Field(
        default=None,
        description="Optional DICOM standard edition label (e.g. '2024a') stamped onto :System",
    )
    ensure_schema: bool = Field(default=True, description="Apply Neo4j DDL schema before ingesting")
    bootstrap_system: bool = Field(
        default=False,
        description="Bootstrap System + GoSmart Health Group + default LLM_Config before ingesting",
    )
    include_references: bool = Field(default=True, description="Ingest references.json nodes")
    include_reference_edges: bool = Field(
        default=True,
        description="Ingest :REFERENCES_STANDARD edges from modules/macros to references",
    )
    dedupe_reference_edges_per_owner: bool = Field(
        default=True,
        description="Deduplicate :REFERENCES_STANDARD edges per (owner_node_id, source_url)",
    )
    dry_run: bool = Field(
        default=False,
        description="Validate seed files and return counts without writing to Neo4j",
    )

    @field_validator("source_dir", mode="before")
    @classmethod
    def _validate_source_dir(cls, v: Any) -> str:
        if isinstance(v, Path):
            v = str(v)
        if not isinstance(v, str) or not v.strip():
            raise ValueError("source_dir must be a non-empty path string.")
        return v.strip()

    @field_validator("test_id", "dictionary_version", mode="before")
    @classmethod
    def _normalize_optional_str(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return str(v).strip() or None

    @field_validator("acted_by", mode="before")
    @classmethod
    def _normalize_acted_by(cls, v: Any) -> str:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "dicom_ingestor"
        return str(v).strip()


class DicomCleanupMessage(BaseModel):
    """Validated message payload for ``DicomIngestionActor`` test-scoped cleanup."""

    type: Literal["CLEANUP_TEST_DATA"] = Field(
        default="CLEANUP_TEST_DATA",
        description="Actor message discriminator",
    )
    test_id: str = Field(..., min_length=1, description="Mandatory non-empty test identifier to purge")

    @field_validator("test_id", mode="before")
    @classmethod
    def _validate_test_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("test_id must be a non-empty string.")
        return v.strip()


class ClinicalTermsIngestMessage(BaseModel):
    """Validated message payload for ``ClinicalTermsIngestionActor`` ingestion requests."""

    type: Literal["INGEST_CLINICAL_TERMS"] = Field(
        default="INGEST_CLINICAL_TERMS",
        description="Actor message discriminator",
    )
    source_dir: str = Field(
        default="./data-source/clinical-terms",
        min_length=1,
        description="Directory containing OHDSI Athena tab-delimited CSV files",
    )
    profile: ClinicalIngestionProfile = Field(
        default=ClinicalIngestionProfile.FULL,
        description="Preset ingestion scope ('full', 'valid', or 'demo-core')",
    )
    vocabularies: Optional[List[str]] = Field(
        default=None,
        description="Optional explicit vocabulary_id allowlist override",
    )
    all_vocabularies: bool = Field(
        default=False,
        description="Ingest all vocabularies present in the Athena export (overrides default clinical allowlist)",
    )
    domains: Optional[List[str]] = Field(
        default=None,
        description="Optional explicit domain_id filter override",
    )
    include_deprecated: Optional[bool] = Field(
        default=None,
        description="Override whether deprecated/upgraded ('D'/'U') concepts are included",
    )
    include_synonyms: bool = Field(default=True, description="Attach synonyms from CONCEPT_SYNONYM.csv")
    synonym_language_ids: Optional[List[int]] = Field(
        default=None,
        description="Optional language_concept_id filter for synonyms (default: English 4180186)",
    )
    all_synonym_languages: bool = Field(
        default=False,
        description="Include synonyms across all languages",
    )
    max_synonyms_per_concept: int = Field(
        default=25,
        gt=0,
        description="Maximum deduplicated synonyms stored per Concept node",
    )
    include_relationships: bool = Field(
        default=True,
        description="Ingest canonical ontology relationships from CONCEPT_RELATIONSHIP.csv",
    )
    include_attribute_edges: bool = Field(
        default=True,
        description="Ingest :HAS_ATTRIBUTE clinical defining edges",
    )
    include_rf2_metadata_edges: bool = Field(
        default=False,
        description="Include SNOMED RF2 administrative edges ('Has status', 'Has Module')",
    )
    include_replaced_by_edges: bool = Field(
        default=True,
        description="Include historical replacement edges (:REPLACED_BY)",
    )
    max_concepts: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional cap on ingested Concept nodes (useful for dev/smoke runs)",
    )
    batch_size: int = Field(default=5000, gt=0, description="Rows per Neo4j UNWIND MERGE write transaction")
    acted_by: str = Field(default="clinical_terms_ingestor", description="Audit actor identifier")
    test_id: Optional[str] = Field(default=None, description="Optional test isolation identifier")
    ensure_schema: bool = Field(default=True, description="Apply Neo4j DDL schema before ingesting")
    bootstrap_system: bool = Field(
        default=False,
        description="Bootstrap System + GoSmart Health Group + default LLM_Config before ingesting",
    )
    dry_run: bool = Field(
        default=False,
        description="Stream and validate CSV files and return counts without writing to Neo4j",
    )

    @field_validator("source_dir", mode="before")
    @classmethod
    def _validate_source_dir(cls, v: Any) -> str:
        if isinstance(v, Path):
            v = str(v)
        if not isinstance(v, str) or not v.strip():
            raise ValueError("source_dir must be a non-empty path string.")
        return v.strip()

    @field_validator("test_id", mode="before")
    @classmethod
    def _normalize_optional_str(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return str(v).strip() or None

    @field_validator("acted_by", mode="before")
    @classmethod
    def _normalize_acted_by(cls, v: Any) -> str:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "clinical_terms_ingestor"
        return str(v).strip()


class ClinicalTermsCleanupMessage(BaseModel):
    """Validated message payload for ``ClinicalTermsIngestionActor`` test-scoped cleanup."""

    type: Literal["CLEANUP_TEST_DATA"] = Field(
        default="CLEANUP_TEST_DATA",
        description="Actor message discriminator",
    )
    test_id: str = Field(..., min_length=1, description="Mandatory non-empty test identifier to purge")

    @field_validator("test_id", mode="before")
    @classmethod
    def _validate_test_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("test_id must be a non-empty string.")
        return v.strip()


class GraphQueryMessage(BaseModel):
    """Validated read-query payload for ``GraphQueryActor`` worker pools."""

    type: Literal["EXECUTE_READ"] = Field(
        default="EXECUTE_READ",
        description="Actor message discriminator",
    )
    query: str = Field(..., min_length=1, description="Cypher read query string")
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Bound Cypher query parameters",
    )
    database: Optional[str] = Field(
        default=None,
        description="Optional Neo4j database name override",
    )


class EmbedTextsMessage(BaseModel):
    """Validated embedding payload for ``EmbeddingActor`` worker pools."""

    type: Literal["EMBED_TEXTS"] = Field(
        default="EMBED_TEXTS",
        description="Actor message discriminator",
    )
    texts: List[str] = Field(default_factory=list, description="Ordered texts to embed")
    config: LLM_Config = Field(..., description="Active embedding LLM_Config")
    task_type: EmbeddingTaskType = Field(
        default="RETRIEVAL_DOCUMENT",
        description="Genkit/Gemini task type for embedding semantics",
    )
    titles: Optional[List[Optional[str]]] = Field(
        default=None,
        description="Optional per-document titles matching texts order",
    )
    use_cache: bool = Field(
        default=True,
        description="Consult and populate the shared ephemeral in-memory EmbeddingCache",
    )


class ExpandQueryPhrasesMessage(BaseModel):
    """Validated LLM query expansion payload for ``LLMExpansionActor`` worker pools."""

    type: Literal["EXPAND_QUERY_PHRASES"] = Field(
        default="EXPAND_QUERY_PHRASES",
        description="Actor message discriminator",
    )
    seed_query: str = Field(..., min_length=1, description="Primary or code-resolved seed query")
    raw_query: str = Field(default="", description="Original raw user query string")
    normalized_query: str = Field(default="", description="Locally normalized query string")
    context_notes: List[str] = Field(
        default_factory=list,
        description="Optional reverse-looked-up dictionary context lines",
    )
    max_phrases: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Maximum number of alternate search phrases to synthesize",
    )
    config: LLM_Config = Field(..., description="Active inference LLM_Config")


__all__ = [
    "DicomIngestMessage",
    "DicomCleanupMessage",
    "ClinicalTermsIngestMessage",
    "ClinicalTermsCleanupMessage",
    "GraphQueryMessage",
    "EmbedTextsMessage",
    "ExpandQueryPhrasesMessage",
]
