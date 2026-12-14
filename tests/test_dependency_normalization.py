from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.evidence.dependencies import make_dependency_reference, normalize_dependencies
from app.evidence.models import SourceType

INCIDENT = uuid4()


def _raw(**over):
    raw = {"check_id": "chk-1", "upstream_service": "checkout", "downstream_service": "payments",
           "status": "healthy", "timestamp": datetime(2026, 11, 17, 12, tzinfo=timezone.utc)}
    raw.update(over)
    return raw


def test_healthy_failing_and_timeout():
    result = normalize_dependencies(INCIDENT, [
        _raw(),
        _raw(check_id="chk-2", status="failing", error="connection refused"),
        _raw(check_id="chk-3", status="timeout", timeout_ms=3000),
    ])
    assert not result.malformed
    healthy, failing, timeout = result.evidence
    assert all(e.source_type is SourceType.DEPENDENCY and e.service == "checkout" for e in result.evidence)
    assert healthy.attributes["status"] == "healthy"
    assert healthy.attributes["downstream_service"] == "payments"
    assert failing.attributes["error"] == "connection refused"
    assert "connection refused" in failing.description
    assert timeout.attributes["timeout_ms"] == 3000
    assert "3000ms" in timeout.description


def test_provenance_and_incident_preserved():
    ev = normalize_dependencies(INCIDENT, [_raw(extra="e")]).evidence[0]
    assert ev.incident_id == INCIDENT
    assert ev.source_reference == make_dependency_reference("checkout", "payments", "chk-1")
    assert ev.attributes["extra"] == "e"
    assert normalize_dependencies(INCIDENT, [_raw()]).evidence[0].evidence_id == ev.evidence_id


def test_reference_components_are_encoded_separately():
    result = normalize_dependencies(INCIDENT, [
        _raw(downstream_service="payments/blue"),
        _raw(downstream_service="payments", check_id="blue/chk-1"),
        _raw(downstream_service="payments%2Fblue"),
        _raw(upstream_service="checkout/edge"),
    ])
    assert not result.malformed
    assert len({ev.source_reference for ev in result.evidence}) == 4
    assert len({ev.evidence_id for ev in result.evidence}) == 4
    assert result.evidence[0].source_reference == "dependencies/checkout/payments%2Fblue/chk-1"
    assert result.evidence[2].source_reference == "dependencies/checkout/payments%252Fblue/chk-1"
    assert result.evidence[3].source_reference == "dependencies/checkout%2Fedge/payments/chk-1"


@pytest.mark.parametrize("timeout_ms", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_timeout_is_missing(timeout_ms):
    result = normalize_dependencies(INCIDENT, [_raw(status="timeout", timeout_ms=timeout_ms)])
    assert not result.malformed
    assert result.evidence[0].attributes["timeout_ms"] is None
    assert "timed out after" not in result.evidence[0].description


def test_oversized_timeout_is_reported_without_aborting_batch():
    result = normalize_dependencies(INCIDENT, [
        _raw(status="timeout", timeout_ms=10**400),
        _raw(check_id="valid", status="timeout", timeout_ms=0),
    ])
    assert len(result.malformed) == 1
    assert result.malformed[0].index == 0
    assert result.malformed[0].check_id == "chk-1"
    assert "timeout_ms" in result.malformed[0].reason
    assert len(result.evidence) == 1
    assert "0ms" in result.evidence[0].description


@pytest.mark.parametrize("status", ["weird", None, 5])
def test_unknown_status_handled(status):
    ev = normalize_dependencies(INCIDENT, [_raw(status=status, timeout_ms=-1)]).evidence[0]
    assert ev.attributes["status"] == "unknown"
    assert ev.attributes["timeout_ms"] is None


@pytest.mark.parametrize("over", [
    {"downstream_service": ""}, {"upstream_service": None}, {"check_id": None},
    {"timestamp": "bad"}, {"timestamp": "2026-11-17T12:00:00"},
])
def test_malformed_reported(over):
    result = normalize_dependencies(INCIDENT, [_raw(**over), "x"])
    assert result.evidence == []
    assert len(result.malformed) == 2
    assert result.malformed[1].reason == "record is not an object"
