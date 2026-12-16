from collections import defaultdict
from collections.abc import Iterable
from datetime import timedelta
from enum import Enum
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from app.evidence.correlation import _metric_value
from app.evidence.models import Evidence, SourceType

_ID_NAMESPACE = uuid5(NAMESPACE_URL, "incidentiq/evidence-assessment")
ERROR_LEVELS = frozenset({"ERROR", "CRITICAL", "FATAL"})


class GapType(str, Enum):
    MISSING_SOURCE = "MISSING_SOURCE"
    MISSING_DATA = "MISSING_DATA"


class ConflictType(str, Enum):
    METRICS_HEALTHY_LOGS_ERRORING = "METRICS_HEALTHY_LOGS_ERRORING"
    DEPENDENCY_HEALTHY_FAILURES_REPORTED = "DEPENDENCY_HEALTHY_FAILURES_REPORTED"


class AssessmentConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    expected_sources: frozenset[SourceType] = frozenset(SourceType)
    window: timedelta = Field(default=timedelta(minutes=15), gt=timedelta(0))
    healthy_error_rate_percent: float = Field(default=1.0, ge=0)


class EvidenceGap(BaseModel):
    """Expected evidence that is absent; `evidence_ids` lists related records, if any."""

    model_config = ConfigDict(frozen=True)

    gap_id: str
    incident_id: UUID
    type: GapType
    source_type: SourceType
    service: str | None = None
    description: str
    evidence_ids: tuple[str, ...] = ()


class EvidenceConflict(BaseModel):
    """Contradicting observations; both sides are referenced by evidence ID."""

    model_config = ConfigDict(frozen=True)

    conflict_id: str
    incident_id: UUID
    type: ConflictType
    service: str
    description: str
    evidence_ids: tuple[str, ...]


class EvidenceAssessment(BaseModel):
    model_config = ConfigDict(frozen=True)

    gaps: tuple[EvidenceGap, ...] = ()
    conflicts: tuple[EvidenceConflict, ...] = ()


def _gap(incident_id, kind, source, service, description, ids=()) -> EvidenceGap:
    ids = tuple(sorted(ids))
    key = f"{incident_id}|{kind.value}|{source.value}|{service}|{'|'.join(ids)}"
    return EvidenceGap(gap_id=str(uuid5(_ID_NAMESPACE, key)), incident_id=incident_id, type=kind,
                       source_type=source, service=service, description=description, evidence_ids=ids)


def _conflict(incident_id, kind, service, description, members: list[Evidence]) -> EvidenceConflict:
    ids = tuple(sorted({m.evidence_id for m in members}))
    key = f"{incident_id}|{kind.value}|{service}|{'|'.join(ids)}"
    return EvidenceConflict(conflict_id=str(uuid5(_ID_NAMESPACE, key)), incident_id=incident_id,
                            type=kind, service=service, description=description, evidence_ids=ids)


def _gaps(incident_id: UUID, records: list[Evidence], cfg: AssessmentConfig) -> list[EvidenceGap]:
    present = {r.source_type for r in records}
    gaps = [
        _gap(incident_id, GapType.MISSING_SOURCE, source, None,
             f"No {source.value.lower()} evidence was collected")
        for source in sorted(cfg.expected_sources - present, key=lambda s: s.value)
    ]
    for r in records:
        if r.source_type is SourceType.METRIC and r.attributes.get("missing"):
            gaps.append(_gap(incident_id, GapType.MISSING_DATA, SourceType.METRIC, r.service,
                             r.description, [r.evidence_id]))
    return gaps


def _near(a: Evidence, b: Evidence, window: timedelta) -> bool:
    return abs(a.timestamp - b.timestamp) <= window


def _conflicts(incident_id: UUID, records: list[Evidence], cfg: AssessmentConfig) -> list[EvidenceConflict]:
    by_source: dict[SourceType, dict[str, list[Evidence]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        by_source[r.source_type][r.service].append(r)

    found = []
    for service, logs in by_source[SourceType.LOG].items():
        errors = [e for e in logs if str(e.attributes.get("level", "")).upper() in ERROR_LEVELS]
        for metric in by_source[SourceType.METRIC].get(service, []):
            value = _metric_value(metric)
            if metric.attributes.get("metric") != "error_rate" or value is None:
                continue
            if value > cfg.healthy_error_rate_percent:
                continue
            for log in errors:
                if _near(metric, log, cfg.window):
                    found.append(_conflict(
                        incident_id, ConflictType.METRICS_HEALTHY_LOGS_ERRORING, service,
                        f"error_rate is {value:g}% but logs report errors: {log.description}",
                        [metric, log]))

    for service, deps in by_source[SourceType.DEPENDENCY].items():
        healthy = [d for d in deps if d.attributes.get("status") == "healthy"]
        bad = [d for d in deps if d.attributes.get("status") in ("failing", "timeout")]
        for ok in healthy:
            for fail in bad:
                if (ok.attributes.get("downstream_service") == fail.attributes.get("downstream_service")
                        and _near(ok, fail, cfg.window)):
                    found.append(_conflict(
                        incident_id, ConflictType.DEPENDENCY_HEALTHY_FAILURES_REPORTED, service,
                        f"{service} dependency reported both healthy and {fail.attributes['status']}",
                        [ok, fail]))
    return found


def assess(evidence: Iterable[Evidence], config: AssessmentConfig | None = None,
           incident_ids: Iterable[UUID] = ()) -> EvidenceAssessment:
    """Report evidence gaps and conflicts. Input evidence is never modified or dropped.

    `incident_ids` lets callers get gaps for incidents that have no evidence at all.
    """
    cfg = config or AssessmentConfig()
    incidents: dict[UUID, list[Evidence]] = defaultdict(list)
    for incident_id in incident_ids:
        incidents[incident_id]
    for record in evidence:
        incidents[record.incident_id].append(record)
    gaps: dict[str, EvidenceGap] = {}
    conflicts: dict[str, EvidenceConflict] = {}
    for incident_id, records in incidents.items():
        for g in _gaps(incident_id, records, cfg):
            gaps[g.gap_id] = g
        for c in _conflicts(incident_id, records, cfg):
            conflicts[c.conflict_id] = c
    return EvidenceAssessment(
        gaps=tuple(sorted(gaps.values(), key=lambda g: (str(g.incident_id), g.type.value, g.source_type.value, g.gap_id))),
        conflicts=tuple(sorted(conflicts.values(), key=lambda c: (str(c.incident_id), c.type.value, c.conflict_id))),
    )
