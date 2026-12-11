import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.evidence.models import Evidence, SourceType

METRIC_REFERENCE_PREFIX = "metrics"
METRIC_UNITS = {
    "request_volume": "requests",
    "p50_latency_ms": "ms",
    "p95_latency_ms": "ms",
    "p99_latency_ms": "ms",
    "error_rate": "percent",
    "cpu_percent": "percent",
    "memory_percent": "percent",
}
_ts = TypeAdapter(AwareDatetime)


class MalformedMetric(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: int
    reason: str


@dataclass
class MetricNormalizationResult:
    evidence: list[Evidence] = field(default_factory=list)
    malformed: list[MalformedMetric] = field(default_factory=list)


def make_metric_reference(service: str, metric: str, start: AwareDatetime, end: AwareDatetime) -> str:
    return f"{METRIC_REFERENCE_PREFIX}/{service}/{metric}/{start.isoformat()}/{end.isoformat()}"


def window_to_records(service: str, window: Any) -> list[dict[str, Any]]:
    """Flatten a MetricsWindow into one raw record per known metric."""
    return [
        {
            "service": service,
            "metric": name,
            "value": getattr(window, name),
            "unit": unit,
            "window_start": window.start,
            "window_end": window.end,
        }
        for name, unit in METRIC_UNITS.items()
    ]


def _text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing or blank '{key}'")
    return value


def _time(raw: Mapping[str, Any], key: str) -> AwareDatetime:
    try:
        return _ts.validate_python(raw.get(key))
    except ValidationError:
        raise ValueError(f"missing or invalid '{key}'") from None


def _normalize_one(incident_id: UUID, raw: Mapping[str, Any]) -> Evidence:
    service = _text(raw, "service")
    metric = _text(raw, "metric")
    start, end = _time(raw, "window_start"), _time(raw, "window_end")
    if start > end:
        raise ValueError("window_start is after window_end")
    unit = raw.get("unit") or METRIC_UNITS.get(metric)

    value = raw.get("value")
    if isinstance(value, bool) or not (value is None or isinstance(value, (int, float))):
        raise ValueError("'value' must be a number or null")
    missing = value is None or (isinstance(value, float) and not math.isfinite(value))
    if missing:
        value = None

    attributes = {
        "metric": metric,
        "value": value,
        "unit": unit,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "missing": missing,
    }
    description = (
        f"{metric} missing for {service}"
        if missing
        else f"{metric}={value}{' ' + unit if unit else ''} for {service}"
    )
    return Evidence.build(
        incident_id=incident_id,
        source_type=SourceType.METRIC,
        service=service,
        timestamp=end,
        description=description,
        source_reference=make_metric_reference(service, metric, start, end),
        attributes=attributes,
    )


def normalize_metrics(incident_id: UUID, records: Iterable[Any]) -> MetricNormalizationResult:
    """Map raw metric records to METRIC evidence.

    Missing/NaN/infinite values still yield evidence flagged `missing`; unusable
    records are reported in `malformed`, never dropped.
    """
    result = MetricNormalizationResult()
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            result.malformed.append(MalformedMetric(index=index, reason="record is not an object"))
            continue
        try:
            result.evidence.append(_normalize_one(incident_id, raw))
        except (ValueError, ValidationError) as exc:
            result.malformed.append(MalformedMetric(index=index, reason=str(exc)))
    return result
