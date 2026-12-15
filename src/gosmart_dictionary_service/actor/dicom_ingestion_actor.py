"""Pykka ThreadingActor orchestrating DICOM dictionary ingestion and test-scoped cleanup."""

from __future__ import annotations

from typing import Any, Dict, Optional

import pykka
from pydantic import ValidationError

from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.ingestor.dicom_ingestor import (
    DicomIngesterService,
    DicomIngestionOptions,
    DicomIngestionReport,
    dicom_ingester_service,
)
from gosmart_dictionary_service.model.actor_message import (
    DicomCleanupMessage,
    DicomIngestMessage,
)
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_OK,
    Result,
)

logger = get_logger("gosmart_ds.actor.dicom_ingestion")


class DicomIngestionActor(pykka.ThreadingActor):
    """Background worker actor running DICOM JSON parsing and Neo4j ingestion."""

    def __init__(
        self,
        ingester: Optional[DicomIngesterService] = None,
    ) -> None:
        super().__init__()
        self._ingester = ingester or dicom_ingester_service

    def on_receive(self, message: Any) -> Result[Any]:
        # Handle cleanup requests
        if isinstance(message, DicomCleanupMessage) or (
            isinstance(message, dict) and message.get("type") == "CLEANUP_TEST_DATA"
        ):
            try:
                cleanup_req = (
                    message if isinstance(message, DicomCleanupMessage) else DicomCleanupMessage.model_validate(message)
                )
            except ValidationError as exc:
                return Result(
                    status=STATUS_BAD_REQUEST,
                    message=f"Invalid DicomCleanupMessage: {exc}",
                    value_type="dict",
                    value=None,
                )
            try:
                payload: Dict[str, Any] = self._ingester.cleanup_test_data_sync(cleanup_req.test_id)
                return Result(
                    status=STATUS_OK,
                    message=payload.get("message", "Test cleanup completed."),
                    value_type="dict",
                    value=payload,
                )
            except Exception as exc:
                logger.error("dicom_cleanup_actor_failed", error=str(exc), exc_info=True)
                return Result(
                    status=STATUS_INTERNAL_ERROR,
                    message=f"DICOM test cleanup failed: {exc}",
                    value_type="dict",
                    value=None,
                )

        # Handle DICOM ingestion requests
        try:
            if isinstance(message, DicomIngestMessage):
                ingest_req = message
            elif isinstance(message, dict):
                ingest_req = DicomIngestMessage.model_validate(message)
            else:
                return Result(
                    status=STATUS_BAD_REQUEST,
                    message=f"Unsupported message type for DicomIngestionActor: {type(message).__name__}",
                    value_type="DicomIngestionReport",
                    value=None,
                )
        except ValidationError as exc:
            logger.warning("dicom_ingestion_actor_invalid_message", error=str(exc))
            return Result(
                status=STATUS_BAD_REQUEST,
                message=f"Invalid DicomIngestMessage: {exc}",
                value_type="DicomIngestionReport",
                value=None,
            )

        try:
            options = DicomIngestionOptions(
                source_dir=ingest_req.source_dir,
                batch_size=ingest_req.batch_size,
                acted_by=ingest_req.acted_by,
                test_id=ingest_req.test_id,
                dictionary_version=ingest_req.dictionary_version,
                ensure_schema=ingest_req.ensure_schema,
                bootstrap_system=ingest_req.bootstrap_system,
                include_references=ingest_req.include_references,
                include_reference_edges=ingest_req.include_reference_edges,
                dedupe_reference_edges_per_owner=ingest_req.dedupe_reference_edges_per_owner,
                dry_run=ingest_req.dry_run,
            )
            report: DicomIngestionReport = self._ingester.ingest_sync(options)
            return Result(
                status=STATUS_OK,
                message=(
                    f"DICOM ingestion completed (dry_run={report.dry_run}, "
                    f"nodes={sum(report.node_counts.values())}, "
                    f"relations={sum(report.relation_counts.values())})."
                ),
                value_type="DicomIngestionReport",
                value=report,
            )
        except Exception as exc:
            logger.error("dicom_ingestion_actor_failed", error=str(exc), exc_info=True)
            return Result(
                status=STATUS_INTERNAL_ERROR,
                message=f"DICOM ingestion failed: {exc}",
                value_type="DicomIngestionReport",
                value=None,
            )


__all__ = ["DicomIngestionActor"]
