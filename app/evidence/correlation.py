from collections import defaultdict
from collections.abc import Iterable
from datetime import timedelta
from enum import Enum
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.evidence.models import Evidence, SourceType

_ID_NAMESPACE = uuid5(NAMESPACE_URL, "incidentiq/correlation")
LATENCY_METRICS = ("p50_latency_ms", "p95_latency_ms", "p99_latency_ms")


class CorrelationType(str, Enum):
    LATENCY_NEAR_DEPLOYMENT = "LATENCY_NEAR_DEPLOYMENT"
    DOWNSTREAM_TIMEOUTS = "DOWNSTREAM_TIMEOUTS"
    DEPENDENT_SERVICE_ERRORS = "DEPENDENT_SERVICE_ERRORS"
    CPU_SATURATION_WITH_LOAD = "CPU_SATURATION_WITH_LOAD"


class CorrelationConfig(BaseModel):
    """Tunable thresholds; `window` bounds how far apart correlated evidence may be."""

    model_config = ConfigDict(frozen=True)

    window: timedelta = Field(default=timedelta(minutes=15), gt=timedelta(0))
    latency_increase_ratio: float = Field(default=1.5, gt=1)
    cpu_saturation_percent: float = Field(default=90, gt=0)
    volume_increase_ratio: float = Field(default=1.25, gt=1)
    min_dependency_events: int = Field(default=2, ge=1)


class Correlation(BaseModel):
    """A relationship between evidence records; references members by ID only."""

    model_config = ConfigDict(frozen=True)

    correlation_id: str
    incident_id: UUID
    type: CorrelationType
    service: str
    description: str
    evidence_ids: tuple[str, ...]
    window_start: AwareDatetime
    window_end: AwareDatetime


def _build(kind: CorrelationType, service: str, description: str, members: list[Evidence]) -> Correlation:
    ids = tuple(sorted({m.evidence_id for m in members}))
    times = [m.timestamp for m in members]
    incident_id = members[0].incident_id
    return Correlation(
        correlation_id=str(uuid5(_ID_NAMESPACE, f"{incident_id}|{kind.value}|{service}|{'|'.join(ids)}")),
        incident_id=incident_id,
        type=kind,
        service=service,
        description=description,
        evidence_ids=ids,
        window_start=min(times),
        window_end=max(times),
    )


def _metric_value(ev: Evidence) -> float | None:
    if ev.attributes.get("missing"):
        return None
    value = ev.attributes.get("value")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _metric_series(evidence: list[Evidence]) -> dict[tuple[str, str], list[Evidence]]:
    series: dict[tuple[str, str], list[Evidence]] = defaultdict(list)
    for ev in evidence:
        if ev.source_type is SourceType.METRIC and _metric_value(ev) is not None:
            series[(ev.service, str(ev.attributes.get("metric")))].append(ev)
    for items in series.values():
        items.sort(key=lambda e: e.timestamp)
    return series


def _increases(items: list[Evidence], ratio: float):
    """Yield (earlier, later) consecutive samples where the value grew by at least `ratio`."""
    for before, after in zip(items, items[1:]):
        base, now = _metric_value(before), _metric_value(after)
        if base is not None and now is not None and base > 0 and now / base >= ratio:
            yield before, after


def _within_window(members: list[Evidence], window: timedelta) -> bool:
    times = [member.timestamp for member in members]
    return max(times) - min(times) <= window


def _latency_near_deployment(evidence, series, cfg):
    deployments = [e for e in evidence if e.source_type is SourceType.DEPLOYMENT]
    for (service, metric), items in series.items():
        if metric not in LATENCY_METRICS:
            continue
        for before, after in _increases(items, cfg.latency_increase_ratio):
            for dep in deployments:
                if dep.service == service and _within_window([before, after, dep], cfg.window):
                    yield _build(
                        CorrelationType.LATENCY_NEAR_DEPLOYMENT, service,
                        f"{metric} rose from {_metric_value(before):g} to {_metric_value(after):g} "
                        f"near deployment: {dep.description}",
                        [before, after, dep],
                    )


def _dependency_clusters(evidence, status, kind, cfg, label):
    groups: dict[tuple[str, str], list[Evidence]] = defaultdict(list)
    seen: set[str] = set()
    for ev in evidence:
        if (ev.source_type is SourceType.DEPENDENCY and ev.attributes.get("status") == status
                and ev.evidence_id not in seen):
            seen.add(ev.evidence_id)
            groups[(ev.service, str(ev.attributes.get("downstream_service")))].append(ev)
    for (upstream, downstream), items in groups.items():
        items.sort(key=lambda e: e.timestamp)
        cluster: list[Evidence] = []
        for ev in items + [None]:
            if ev is not None and (not cluster or ev.timestamp - cluster[0].timestamp <= cfg.window):
                cluster.append(ev)
                continue
            if len(cluster) >= cfg.min_dependency_events:
                yield _build(kind, upstream, f"{len(cluster)} {label} from {upstream} to {downstream}", cluster)
            if ev is not None:
                cluster = [item for item in cluster if ev.timestamp - item.timestamp <= cfg.window]
                cluster.append(ev)


def _cpu_with_load(series, cfg):
    volumes = {s: items for (s, m), items in series.items() if m == "request_volume"}
    for (service, metric), items in series.items():
        if metric != "cpu_percent":
            continue
        for cpu in items:
            if _metric_value(cpu) < cfg.cpu_saturation_percent:
                continue
            for before, after in _increases(volumes.get(service, []), cfg.volume_increase_ratio):
                if _within_window([cpu, before, after], cfg.window):
                    yield _build(
                        CorrelationType.CPU_SATURATION_WITH_LOAD, service,
                        f"cpu_percent={_metric_value(cpu):g} while request_volume rose "
                        f"from {_metric_value(before):g} to {_metric_value(after):g}",
                        [cpu, before, after],
                    )


def correlate(evidence: Iterable[Evidence], config: CorrelationConfig | None = None) -> list[Correlation]:
    """Find cross-source relationships. Input evidence is never modified."""
    cfg = config or CorrelationConfig()
    incidents: dict[UUID, list[Evidence]] = defaultdict(list)
    for record in evidence:
        incidents[record.incident_id].append(record)
    found = []
    for records in incidents.values():
        series = _metric_series(records)
        found.extend([
            *_latency_near_deployment(records, series, cfg),
            *_dependency_clusters(records, "timeout", CorrelationType.DOWNSTREAM_TIMEOUTS, cfg, "dependency timeouts"),
            *_dependency_clusters(records, "failing", CorrelationType.DEPENDENT_SERVICE_ERRORS, cfg, "dependency errors"),
            *_cpu_with_load(series, cfg),
        ])
    unique = {c.correlation_id: c for c in found}
    return sorted(unique.values(), key=lambda c: (c.window_start, c.correlation_id))
