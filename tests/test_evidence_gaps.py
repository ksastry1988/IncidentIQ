from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.evidence.gaps import AssessmentConfig, ConflictType, GapType, assess
from app.evidence.logs import normalize_logs
from app.evidence.metrics import normalize_metrics
from app.evidence.models import SourceType

INCIDENT = uuid4()
T0 = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


def _metrics(value, metric="error_rate"):
    return normalize_metrics(INCIDENT, [{
        "service": "checkout", "metric": metric, "value": value,
        "window_start": T0 - timedelta(minutes=1), "window_end": T0}]).evidence


def _logs(severity, minutes=2):
    return normalize_logs(INCIDENT, [{
        "id": "l1", "service": "checkout", "message": "boom", "severity": severity,
        "timestamp": T0 + timedelta(minutes=minutes)}]).evidence


def test_missing_source_yields_gap():
    evidence = _metrics(0.1) + _logs("INFO")
    result = assess(evidence, AssessmentConfig(expected_sources={SourceType.LOG, SourceType.DEPLOYMENT}))
    assert [(g.type, g.source_type) for g in result.gaps] == [(GapType.MISSING_SOURCE, SourceType.DEPLOYMENT)]


def test_missing_metric_value_yields_gap_referencing_evidence():
    evidence = _metrics(None)
    result = assess(evidence, AssessmentConfig(expected_sources={SourceType.METRIC}))
    (gap,) = result.gaps
    assert gap.type is GapType.MISSING_DATA
    assert gap.evidence_ids == (evidence[0].evidence_id,)


def test_conflict_retains_both_evidence_ids():
    evidence = _metrics(0.1) + _logs("ERROR")
    original = list(evidence)
    result = assess(evidence)
    (conflict,) = result.conflicts
    assert conflict.type is ConflictType.METRICS_HEALTHY_LOGS_ERRORING
    assert set(conflict.evidence_ids) == {e.evidence_id for e in evidence}
    assert evidence == original


def test_no_conflict():
    assert assess(_metrics(0.1) + _logs("INFO")).conflicts == ()
    assert assess(_metrics(50) + _logs("ERROR")).conflicts == ()
    assert assess(_metrics(0.1) + _logs("ERROR", minutes=120)).conflicts == ()
