from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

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


@pytest.mark.parametrize("status", ["timeout", "failing"])
def test_dependency_events_are_isolated_by_incident(status):
    first, second = _deps(status, 0, 5)
    other_incident = uuid4()
    assert correlate([first, second.model_copy(update={"incident_id": other_incident})]) == []

    other_first, other_second = [
        e.model_copy(update={"incident_id": other_incident, "evidence_id": f"other-{e.evidence_id}"})
        for e in (first, second)
    ]
    correlations = correlate([first, other_first, second, other_second])
    assert {c.incident_id for c in correlations} == {INCIDENT, other_incident}
    for corr in correlations:
        expected = (first, second) if corr.incident_id == INCIDENT else (other_first, other_second)
        assert set(corr.evidence_ids) == {e.evidence_id for e in expected}


def test_metric_correlations_are_isolated_by_incident():
    other_incident = uuid4()
    latency = _metrics(_metric("checkout", "p95_latency_ms", 100, 0),
                       _metric("checkout", "p95_latency_ms", 400, 10))
    deploy = _deploy(10)[0]
    assert correlate(latency + [deploy.model_copy(update={"incident_id": other_incident})]) == []
    assert correlate([latency[0], latency[1].model_copy(update={"incident_id": other_incident}), deploy]) == []

    volume = _metrics(_metric("checkout", "request_volume", 100, 0),
                      _metric("checkout", "request_volume", 300, 5),
                      _metric("checkout", "cpu_percent", 97, 6))
    assert correlate(volume[:2] + [volume[2].model_copy(update={"incident_id": other_incident})]) == []
    assert correlate([volume[0], volume[1].model_copy(update={"incident_id": other_incident}), volume[2]]) == []


def test_latency_window_includes_baseline():
    metrics = _metrics(_metric("checkout", "p95_latency_ms", 100, 0),
                       _metric("checkout", "p95_latency_ms", 400, 60))
    evidence = metrics + _deploy(60)
    assert correlate(evidence) == []
    assert _types(evidence, window=timedelta(minutes=60)) == [CorrelationType.LATENCY_NEAR_DEPLOYMENT]


def test_cpu_window_includes_baseline():
    evidence = _metrics(_metric("checkout", "request_volume", 100, 0),
                        _metric("checkout", "request_volume", 300, 60),
                        _metric("checkout", "cpu_percent", 97, 60))
    assert correlate(evidence) == []
    assert _types(evidence, window=timedelta(minutes=60)) == [CorrelationType.CPU_SATURATION_WITH_LOAD]


@pytest.mark.parametrize("status", ["timeout", "failing"])
def test_duplicate_dependency_events_do_not_count_twice(status):
    first, second = _deps(status, 0, 5)
    assert correlate([first, first]) == []
    (corr,) = correlate([first, first, second])
    assert set(corr.evidence_ids) == {first.evidence_id, second.evidence_id}
    assert corr.description.startswith("2 ")


@pytest.mark.parametrize("status", ["timeout", "failing"])
def test_dependency_clusters_retain_overlapping_events(status):
    evidence = _deps(status, 0, 14, 16, 18)
    (corr,) = correlate(evidence, CorrelationConfig(min_dependency_events=3))
    assert set(corr.evidence_ids) == {e.evidence_id for e in evidence[1:]}
    assert corr.window_end - corr.window_start <= timedelta(minutes=15)
