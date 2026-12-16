from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.evidence.bundle import build_evidence_bundle, trace_evidence
from app.evidence.models import SourceType

INCIDENT = uuid4()
T0 = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


def _sources():
    def metric(minute, value, name="error_rate"):
        return {"service": "checkout", "metric": name, "value": value,
                "window_start": T0 + timedelta(minutes=minute - 1), "window_end": T0 + timedelta(minutes=minute)}

    return {
        "logs": [{"id": "l1", "service": "checkout", "message": "boom", "severity": "ERROR",
                  "timestamp": T0 + timedelta(minutes=2)}],
        "metrics": [metric(1, 0.1), metric(1, 100, "p95_latency_ms"), metric(5, 300, "p95_latency_ms"),
                    metric(6, None, "cpu_percent"), "bad"],
        "deployments": [{"deployment_id": "d1", "service": "checkout", "version": "1.2",
                         "change_summary": "tweak", "timestamp": T0 + timedelta(minutes=3)}],
        "dependencies": [{"check_id": "c1", "upstream_service": "checkout", "downstream_service": "db",
                          "status": "healthy", "timestamp": T0},
                         {"check_id": "c2", "upstream_service": "checkout", "downstream_service": "db",
                          "status": "failing", "timestamp": T0 + timedelta(minutes=1)}],
    }


def test_bundle_contains_everything_and_traces_to_source():
    sources = _sources()
    bundle = build_evidence_bundle(INCIDENT, **sources)

    assert {e.source_type for e in bundle.evidence} == set(SourceType)
    assert bundle.correlations and bundle.gaps and bundle.conflicts
    assert [m.source_type for m in bundle.malformed] == [SourceType.METRIC]
    assert all(e.incident_id == INCIDENT for e in bundle.evidence)

    for ev in bundle.evidence:
        trace = trace_evidence(ev, **sources)
        assert trace.incident_id == INCIDENT
        assert trace.source_record is not None
        assert trace.source_reference == ev.source_reference

    for item in [*bundle.correlations, *bundle.gaps, *bundle.conflicts]:
        assert item.incident_id == INCIDENT
        assert {e.evidence_id for e in bundle.evidence_for(item)} == set(item.evidence_ids)


def test_empty_incident_bundle_reports_gaps():
    bundle = build_evidence_bundle(INCIDENT)
    assert not bundle.evidence and len(bundle.gaps) == len(SourceType)
    other = trace_evidence(build_evidence_bundle(INCIDENT, **_sources()).evidence[0])
    assert other.source_record is None
