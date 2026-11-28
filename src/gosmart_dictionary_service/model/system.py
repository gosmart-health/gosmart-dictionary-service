"""Domain node and API models for the root System entity."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, ClassVar, Dict

from pydantic import Field

from gosmart_dictionary_service.model.auditable import AuditableNode

DEFAULT_SYSTEM_NAME = "GoSmart Health Dictionary Service"
DEFAULT_SYSTEM_OWNER = "GoSmart Health"
DEFAULT_SYSTEM_ADDRESS = "Half Moon Bay, California"
DEFAULT_SYSTEM_EMAIL = "admin@gosmart.health"
DEFAULT_SYSTEM_PHONE = "+1 (650) 535-0097"
DEFAULT_SYSTEM_SERIAL_NUMBER = "GSH-DS-0001"


class SystemNode(AuditableNode):
    """Auditable graph node representing the root GoSmart DS platform instance (``:System``)."""

    __label__: ClassVar[str] = "System"

    name: str = Field(default=DEFAULT_SYSTEM_NAME, description="Name of the system")
    owner: str = Field(default=DEFAULT_SYSTEM_OWNER, description="Owner user or organization")
    address: str = Field(default=DEFAULT_SYSTEM_ADDRESS, description="Physical address string")
    email: str = Field(default=DEFAULT_SYSTEM_EMAIL, description="Contact email address (non-auth)")
    phone: str = Field(default=DEFAULT_SYSTEM_PHONE, description="Contact phone number (non-auth)")
    serial_number: str = Field(default=DEFAULT_SYSTEM_SERIAL_NUMBER, description="System serial number")
    installed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Installation UTC timestamp",
    )

    def get_identity_subset(self) -> Dict[str, Any]:
        subset: Dict[str, Any] = {
            "entity": self.__label__,
            "serial_number": self.serial_number.strip(),
        }
        if self.test_id:
            subset["test_id"] = self.test_id
        return subset

    def to_neo4j_properties(self) -> Dict[str, Any]:
        """Serialize model fields into Neo4j-compatible primitives."""
        data = self.model_dump()
        for key, val in list(data.items()):
            if isinstance(val, datetime):
                data[key] = val.isoformat()
        return data


__all__ = [
    "DEFAULT_SYSTEM_NAME",
    "DEFAULT_SYSTEM_OWNER",
    "DEFAULT_SYSTEM_ADDRESS",
    "DEFAULT_SYSTEM_EMAIL",
    "DEFAULT_SYSTEM_PHONE",
    "DEFAULT_SYSTEM_SERIAL_NUMBER",
    "SystemNode",
]
