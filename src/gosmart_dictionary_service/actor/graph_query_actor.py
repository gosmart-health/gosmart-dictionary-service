"""Pykka ThreadingActor implementing read-only Neo4j Cypher execution via the sync driver."""

from __future__ import annotations

from typing import Any, Dict, List, LiteralString, Optional, cast

import pykka
from pydantic import ValidationError

from gosmart_dictionary_service.actor.pool import dispatch_actor_message
from gosmart_dictionary_service.core.logging import get_logger
from gosmart_dictionary_service.db.neo4j import Neo4jClient, neo4j_client
from gosmart_dictionary_service.model.actor_message import GraphQueryMessage
from gosmart_dictionary_service.model.result import (
    STATUS_BAD_REQUEST,
    STATUS_INTERNAL_ERROR,
    STATUS_OK,
    Result,
)

logger = get_logger("gosmart_ds.actor.graph_query")


class GraphQueryActor(pykka.ThreadingActor):
    """Worker actor executing Neo4j read transactions on the sync Bolt connection pool."""

    def __init__(self, client: Optional[Neo4jClient] = None) -> None:
        super().__init__()
        self._client = client or neo4j_client

    def on_receive(self, message: Any) -> Optional[Result[List[Dict[str, Any]]]]:
        return dispatch_actor_message(self._handle_message, message)

    def _handle_message(self, message: Any) -> Result[List[Dict[str, Any]]]:
        try:
            if isinstance(message, GraphQueryMessage):
                req = message
            elif isinstance(message, dict):
                req = GraphQueryMessage.model_validate(message)
            else:
                return Result(
                    status=STATUS_BAD_REQUEST,
                    message=f"Unsupported message type for GraphQueryActor: {type(message).__name__}",
                    value_type="list[dict]",
                    value=None,
                )
        except ValidationError as exc:
            logger.warning("graph_query_actor_invalid_message", error=str(exc))
            return Result(
                status=STATUS_BAD_REQUEST,
                message=f"Invalid GraphQueryMessage: {exc}",
                value_type="list[dict]",
                value=None,
            )

        try:
            driver = self._client.get_sync_driver()
            target_db = req.database or self._client.settings.DB_DATABASE
            with driver.session(database=target_db) as session:

                def _run_read(tx: Any) -> List[Dict[str, Any]]:
                    return [record.data() for record in tx.run(cast(LiteralString, req.query), req.parameters)]

                rows: List[Dict[str, Any]] = session.execute_read(_run_read)
            return Result(
                status=STATUS_OK,
                message=f"Read query returned {len(rows)} row(s).",
                value_type="list[dict]",
                value=rows,
            )
        except Exception as exc:
            logger.error("graph_query_actor_failed", error=str(exc), exc_info=True)
            return Result(
                status=STATUS_INTERNAL_ERROR,
                message=f"Neo4j read query failed: {exc}",
                value_type="list[dict]",
                value=None,
            )


__all__ = ["GraphQueryActor"]
