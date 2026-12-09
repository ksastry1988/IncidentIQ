from enum import Enum
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

_ID_NAMESPACE = uuid5(NAMESPACE_URL, "incidentiq/evidence")


class SourceType(str, Enum):
    LOG = "LOG"
    METRIC = "METRIC"
    DEPLOYMENT = "DEPLOYMENT"
    DEPENDENCY = "DEPENDENCY"


def make_evidence_id(incident_id: UUID, source_type: SourceType, source_reference: str) -> str:
    """Deterministic ID: the same incident/source/reference always yields the same ID."""
    return str(uuid5(_ID_NAMESPACE, f"{incident_id}|{SourceType(source_type).value}|{source_reference}"))


class Evidence(BaseModel):
    """Common record shape shared by every evidence source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: str = Field(min_length=1, max_length=255)
    incident_id: UUID
    source_type: SourceType
    service: str = Field(min_length=1, max_length=255)
    timestamp: AwareDatetime
    description: str = Field(min_length=1)
    source_reference: str = Field(min_length=1, max_length=1024)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("evidence_id", "service", "description", "source_reference")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @classmethod
    def build(
        cls,
        *,
        incident_id: UUID,
        source_type: SourceType,
        service: str,
        timestamp: AwareDatetime,
        description: str,
        source_reference: str,
        attributes: dict[str, Any] | None = None,
    ) -> "Evidence":
        """Create a record with a stable, content-derived evidence ID."""
        return cls(
            evidence_id=make_evidence_id(incident_id, source_type, source_reference),
            incident_id=incident_id,
            source_type=source_type,
            service=service,
            timestamp=timestamp,
            description=description,
            source_reference=source_reference,
            attributes={} if attributes is None else attributes,
        )
