from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.evidence.models import Evidence, SourceType

DEPLOYMENT_REFERENCE_PREFIX = "deployments"
_CORE_FIELDS = {"deployment_id", "id", "service", "version", "timestamp", "change_summary", "status"}
_ts = TypeAdapter(AwareDatetime)


class MalformedDeployment(BaseModel):
    """A raw deployment record that could not be normalized, with the reason."""

    model_config = ConfigDict(frozen=True)

    index: int
    deployment_id: str | None
    reason: str


@dataclass
class DeploymentNormalizationResult:
    evidence: list[Evidence] = field(default_factory=list)
    malformed: list[MalformedDeployment] = field(default_factory=list)


def make_deployment_reference(service: str, deployment_id: str) -> str:
    return f"{DEPLOYMENT_REFERENCE_PREFIX}/{service}/{deployment_id}"


def _text(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value
    raise ValueError(f"missing or blank '{keys[0]}'")


def _normalize_one(incident_id: UUID, raw: Mapping[str, Any]) -> Evidence:
    deployment_id = _text(raw, "deployment_id", "id")
    service = _text(raw, "service")
    version = _text(raw, "version")
    change = _text(raw, "change_summary")
    try:
        raw_ts = raw.get("timestamp")
        if not isinstance(raw_ts, (str, datetime)):
            raise ValueError
        timestamp = _ts.validate_python(raw_ts)
    except (ValidationError, ValueError):
        raise ValueError("missing or invalid 'timestamp'") from None

    status = getattr(raw.get("status"), "value", raw.get("status"))
    attributes = {k: v for k, v in raw.items() if k not in _CORE_FIELDS}
    attributes.update(
        deployment_id=deployment_id,
        version=version,
        change_description=change,
        status=status if isinstance(status, str) else None,
    )
    return Evidence.build(
        incident_id=incident_id,
        source_type=SourceType.DEPLOYMENT,
        service=service,
        timestamp=timestamp,
        description=f"Deployed {version} to {service}: {change}",
        source_reference=make_deployment_reference(service, deployment_id),
        attributes=attributes,
    )


def normalize_deployments(
    incident_id: UUID, records: Iterable[Any]
) -> DeploymentNormalizationResult:
    """Map raw deployment records to DEPLOYMENT evidence; unusable records are reported, never dropped."""
    result = DeploymentNormalizationResult()
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            result.malformed.append(
                MalformedDeployment(index=index, deployment_id=None, reason="record is not an object")
            )
            continue
        try:
            result.evidence.append(_normalize_one(incident_id, raw))
        except ValueError as exc:
            dep_id = raw.get("deployment_id", raw.get("id"))
            result.malformed.append(
                MalformedDeployment(
                    index=index,
                    deployment_id=dep_id if isinstance(dep_id, str) else None,
                    reason=str(exc),
                )
            )
    return result
