from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.evidence.correlation import CorrelationConfig, CorrelationType, correlate
from app.evidence.dependencies import normalize_dependencies
from app.evidence.deployments import normalize_deployments
from app.evidence.metrics import normalize_metrics

INCIDENT = uuid4()
T0 = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


def _metric(service, metric, value, minutes):
    end = T0 + timedelta(minutes=minutes)
    return {"service": service, "metric": metric, "value": value,
            "window_start": end - timedelta(minutes=1), "window_end": end}


def _metrics(*records):
    return normalize_metrics(INCIDENT, records).evidence


def _deploy(minutes, service="checkout"):
    return normalize_deployments(INCIDENT, [{
        "deployment_id": "d1", "service": service, "version": "v2", "change_summary": "x",
        "timestamp": T0 + timedelta(minutes=minutes)}]).evidence


def _deps(status, *minutes):
    return normalize_dependencies(INCIDENT, [
        {"check_id": f"c{m}", "upstream_service": "checkout", "downstream_service": "payments",
         "status": status, "timestamp": T0 + timedelta(minutes=m)} for m in minutes]).evidence


def _types(evidence, **cfg):
    return [c.type for c in correlate(evidence, CorrelationConfig(**cfg))]


def test_latency_near_deployment():
    metrics = _metrics(_metric("checkout", "p95_latency_ms", 100, 0), _metric("checkout", "p95_latency_ms", 400, 10))
    deploy = _deploy(8)
    evidence = metrics + deploy
    (corr,) = correlate(evidence)
    assert corr.type is CorrelationType.LATENCY_NEAR_DEPLOYMENT
    assert set(corr.evidence_ids) == {e.evidence_id for e in evidence}


def test_latency_out_of_window_and_configurable():
    evidence = _metrics(_metric("checkout", "p95_latency_ms", 100, 0), _metric("checkout", "p95_latency_ms", 400, 10)) + _deploy(60)
    assert correlate(evidence) == []
    assert _types(evidence, window=timedelta(hours=2)) == [CorrelationType.LATENCY_NEAR_DEPLOYMENT]


def test_downstream_timeouts():
    evidence = _deps("timeout", 0, 5)
    (corr,) = correlate(evidence)
    assert corr.type is CorrelationType.DOWNSTREAM_TIMEOUTS
    assert set(corr.evidence_ids) == {e.evidence_id for e in evidence}
    assert correlate(_deps("timeout", 0, 60)) == []


def test_dependent_service_errors():
    evidence = _deps("failing", 0, 5)
    (corr,) = correlate(evidence)
    assert corr.type is CorrelationType.DEPENDENT_SERVICE_ERRORS
    assert set(corr.evidence_ids) == {e.evidence_id for e in evidence}
    assert correlate(_deps("failing", 0, 60)) == []


def test_cpu_saturation_with_volume_increase():
    metrics = _metrics(_metric("checkout", "request_volume", 100, 0), _metric("checkout", "request_volume", 300, 5),
                       _metric("checkout", "cpu_percent", 97, 6))
    (corr,) = correlate(metrics)
    assert corr.type is CorrelationType.CPU_SATURATION_WITH_LOAD
    assert set(corr.evidence_ids) == {e.evidence_id for e in metrics}


def test_cpu_negative_cases():
    flat = _metrics(_metric("checkout", "request_volume", 100, 0), _metric("checkout", "request_volume", 105, 5),
                    _metric("checkout", "cpu_percent", 97, 6))
    assert correlate(flat) == []
    late = _metrics(_metric("checkout", "request_volume", 100, 0), _metric("checkout", "request_volume", 300, 5),
                    _metric("checkout", "cpu_percent", 97, 120))
    assert correlate(late) == []


def test_originals_unchanged():
    evidence = _deps("timeout", 0, 5)
    snapshot = [e.model_copy(deep=True) for e in evidence]
    correlate(evidence)
    assert evidence == snapshot
