from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.evidence.models import Evidence, SourceType

LOG_REFERENCE_PREFIX = "logs"
_CORE_FIELDS = {"id", "service", "timestamp", "message", "severity", "level"}
_timestamp_adapter = TypeAdapter(AwareDatetime)


class MalformedLog(BaseModel):
    """A raw log record that could not be normalized, with the reason."""

    model_config = ConfigDict(frozen=True)

    index: int
    log_id: str | None
    reason: str


@dataclass
class LogNormalizationResult:
    evidence: list[Evidence] = field(default_factory=list)
    malformed: list[MalformedLog] = field(default_factory=list)


def make_log_reference(service: str, log_id: str) -> str:
    return f"{LOG_REFERENCE_PREFIX}/{service}/{log_id}"


def _text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing or blank '{key}'")
    return value


def _normalize_one(incident_id: UUID, raw: Mapping[str, Any]) -> Evidence:
    log_id = _text(raw, "id")
    service = _text(raw, "service")
    message = _text(raw, "message")

    level = raw.get("severity", raw.get("level"))
    level = getattr(level, "value", level)
    if not isinstance(level, str) or not level.strip():
        raise ValueError("missing or blank 'severity'")

    timestamp = raw.get("timestamp")
    if isinstance(timestamp, datetime):
        timestamp = _timestamp_adapter.validate_python(timestamp)
    elif isinstance(timestamp, str):
        timestamp = _timestamp_adapter.validate_python(timestamp)
    else:
        raise ValueError("missing or invalid 'timestamp'")

    attributes = {k: v for k, v in raw.items() if k not in _CORE_FIELDS}
    attributes["level"] = level.upper()
    attributes["log_id"] = log_id

    return Evidence.build(
        incident_id=incident_id,
        source_type=SourceType.LOG,
        service=service,
        timestamp=timestamp,
        description=message,
        source_reference=make_log_reference(service, log_id),
        attributes=attributes,
    )


def normalize_logs(incident_id: UUID, records: Iterable[Any]) -> LogNormalizationResult:
    """Map raw log records to LOG evidence; unusable records are reported, never dropped."""
    result = LogNormalizationResult()
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            result.malformed.append(
                MalformedLog(index=index, log_id=None, reason="record is not an object")
            )
            continue
        try:
            result.evidence.append(_normalize_one(incident_id, raw))
        except (ValueError, ValidationError) as exc:
            log_id = raw.get("id")
            result.malformed.append(
                MalformedLog(
                    index=index,
                    log_id=log_id if isinstance(log_id, str) else None,
                    reason=_reason(exc),
                )
            )
    return result


def _reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
    return str(exc)


def resolve_log_reference(reference: str, records: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Return the original raw record a LOG evidence source_reference points to."""
    for raw in records:
        if (
            isinstance(raw, Mapping)
            and isinstance(raw.get("service"), str)
            and isinstance(raw.get("id"), str)
            and make_log_reference(raw["service"], raw["id"]) == reference
        ):
            return raw
    return None
