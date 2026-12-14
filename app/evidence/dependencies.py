from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import Any
from urllib.parse import quote
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.evidence.models import Evidence, SourceType

DEPENDENCY_REFERENCE_PREFIX = "dependencies"
KNOWN_STATUSES = {"healthy", "degraded", "failing", "timeout"}
_CORE_FIELDS = {
    "check_id", "id", "upstream_service", "downstream_service", "status",
    "error", "timeout_ms", "timestamp",
}
_ts = TypeAdapter(AwareDatetime)


class MalformedDependency(BaseModel):
    """A raw dependency record that could not be normalized, with the reason."""

    model_config = ConfigDict(frozen=True)

    index: int
    check_id: str | None
    reason: str


@dataclass
class DependencyNormalizationResult:
    evidence: list[Evidence] = field(default_factory=list)
    malformed: list[MalformedDependency] = field(default_factory=list)


def make_dependency_reference(upstream: str, downstream: str, check_id: str) -> str:
    components = (upstream, downstream, check_id)
    return f"{DEPENDENCY_REFERENCE_PREFIX}/" + "/".join(quote(part, safe="") for part in components)


def _text(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value
    raise ValueError(f"missing or blank '{keys[0]}'")


def _optional_text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _normalize_one(incident_id: UUID, raw: Mapping[str, Any]) -> Evidence:
    check_id = _text(raw, "check_id", "id")
    upstream = _text(raw, "upstream_service")
    downstream = _text(raw, "downstream_service")
    try:
        raw_ts = raw.get("timestamp")
        if not isinstance(raw_ts, (str, datetime)):
            raise ValueError
        timestamp = _ts.validate_python(raw_ts)
    except (ValidationError, ValueError):
        raise ValueError("missing or invalid 'timestamp'") from None

    raw_status = getattr(raw.get("status"), "value", raw.get("status"))
    status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    if status not in KNOWN_STATUSES:
        status = "unknown"

    timeout_ms = raw.get("timeout_ms")
    if (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float))
            or timeout_ms < 0 or (isinstance(timeout_ms, float) and not isfinite(timeout_ms))):
        timeout_ms = None
    error = _optional_text(raw, "error")

    description = f"{upstream} -> {downstream} dependency is {status}"
    if status == "timeout" and timeout_ms is not None:
        try:
            description += f" (timed out after {timeout_ms:g}ms)"
        except OverflowError:
            raise ValueError("invalid 'timeout_ms': value is too large") from None
    if error:
        description += f": {error}"

    attributes = {k: v for k, v in raw.items() if k not in _CORE_FIELDS}
    attributes.update(
        check_id=check_id,
        upstream_service=upstream,
        downstream_service=downstream,
        status=status,
        error=error,
        timeout_ms=timeout_ms,
    )
    return Evidence.build(
        incident_id=incident_id,
        source_type=SourceType.DEPENDENCY,
        service=upstream,
        timestamp=timestamp,
        description=description,
        source_reference=make_dependency_reference(upstream, downstream, check_id),
        attributes=attributes,
    )


def normalize_dependencies(
    incident_id: UUID, records: Iterable[Any]
) -> DependencyNormalizationResult:
    """Map raw dependency check results to DEPENDENCY evidence; unusable records are reported, never dropped."""
    result = DependencyNormalizationResult()
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            result.malformed.append(
                MalformedDependency(index=index, check_id=None, reason="record is not an object")
            )
            continue
        try:
            result.evidence.append(_normalize_one(incident_id, raw))
        except ValueError as exc:
            check_id = raw.get("check_id", raw.get("id"))
            result.malformed.append(
                MalformedDependency(
                    index=index,
                    check_id=check_id if isinstance(check_id, str) else None,
                    reason=str(exc),
                )
            )
    return result
