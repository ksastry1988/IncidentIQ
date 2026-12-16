from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.evidence.correlation import Correlation, CorrelationConfig, correlate
from app.evidence.dependencies import normalize_dependencies
from app.evidence.deployments import normalize_deployments
from app.evidence.gaps import AssessmentConfig, EvidenceConflict, EvidenceGap, assess
from app.evidence.logs import normalize_logs
from app.evidence.metrics import normalize_metrics
from app.evidence.models import Evidence, SourceType

_NORMALIZERS = {
    SourceType.LOG: normalize_logs,
    SourceType.METRIC: normalize_metrics,
    SourceType.DEPLOYMENT: normalize_deployments,
    SourceType.DEPENDENCY: normalize_dependencies,
}


class MalformedRecord(BaseModel):
    """A raw record that could not be normalized; kept so nothing is silently lost."""

    model_config = ConfigDict(frozen=True)

    source_type: SourceType
    index: int
    reason: str


class EvidenceBundle(BaseModel):
    """Everything known about one incident, for RCA; items reference evidence by ID."""

    model_config = ConfigDict(frozen=True)

    incident_id: UUID
    evidence: tuple[Evidence, ...] = ()
    correlations: tuple[Correlation, ...] = ()
    gaps: tuple[EvidenceGap, ...] = ()
    conflicts: tuple[EvidenceConflict, ...] = ()
    malformed: tuple[MalformedRecord, ...] = Field(default=())

    def evidence_for(self, item: Correlation | EvidenceGap | EvidenceConflict) -> list[Evidence]:
        """Evidence records a correlation, gap or conflict is derived from."""
        by_id = {e.evidence_id: e for e in self.evidence}
        return [by_id[i] for i in item.evidence_ids if i in by_id]


@dataclass(frozen=True)
class Provenance:
    """Trace from one evidence record back to its incident and original source record."""

    evidence: Evidence
    incident_id: UUID
    source_type: SourceType
    source_reference: str
    source_record: Mapping[str, Any] | None


def build_evidence_bundle(
    incident_id: UUID,
    *,
    logs: Iterable[Any] = (),
    metrics: Iterable[Any] = (),
    deployments: Iterable[Any] = (),
    dependencies: Iterable[Any] = (),
    correlation_config: CorrelationConfig | None = None,
    assessment_config: AssessmentConfig | None = None,
) -> EvidenceBundle:
    """Normalize all sources for an incident, then correlate and assess into one bundle."""
    raw = {
        SourceType.LOG: logs,
        SourceType.METRIC: metrics,
        SourceType.DEPLOYMENT: deployments,
        SourceType.DEPENDENCY: dependencies,
    }
    evidence: dict[str, Evidence] = {}
    malformed: list[MalformedRecord] = []
    for source, records in raw.items():
        result = _NORMALIZERS[source](incident_id, records)
        for ev in result.evidence:
            evidence.setdefault(ev.evidence_id, ev)
        malformed.extend(
            MalformedRecord(source_type=source, index=m.index, reason=m.reason) for m in result.malformed
        )
    ordered = sorted(evidence.values(), key=lambda e: (e.timestamp, e.evidence_id))
    assessment = assess(ordered, assessment_config, incident_ids=[incident_id])
    return EvidenceBundle(
        incident_id=incident_id,
        evidence=tuple(ordered),
        correlations=tuple(correlate(ordered, correlation_config)),
        gaps=assessment.gaps,
        conflicts=assessment.conflicts,
        malformed=tuple(malformed),
    )


def trace_evidence(
    evidence: Evidence,
    *,
    logs: Iterable[Any] = (),
    metrics: Iterable[Any] = (),
    deployments: Iterable[Any] = (),
    dependencies: Iterable[Any] = (),
) -> Provenance:
    """Find the original raw record behind an evidence record (None if it is not in the given sources)."""
    sources = {
        SourceType.LOG: logs,
        SourceType.METRIC: metrics,
        SourceType.DEPLOYMENT: deployments,
        SourceType.DEPENDENCY: dependencies,
    }
    original = None
    for raw in sources[evidence.source_type]:
        if not isinstance(raw, Mapping):
            continue
        normalized = _NORMALIZERS[evidence.source_type](evidence.incident_id, [raw]).evidence
        if normalized and normalized[0].source_reference == evidence.source_reference:
            original = raw
            break
    return Provenance(
        evidence=evidence,
        incident_id=evidence.incident_id,
        source_type=evidence.source_type,
        source_reference=evidence.source_reference,
        source_record=original,
    )
