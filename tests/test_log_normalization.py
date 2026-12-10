from datetime import datetime, timezone
from uuid import uuid4

from app.evidence.logs import normalize_logs, resolve_log_reference
from app.evidence.models import SourceType
from app.simulated_logs.source import EVENTS

INCIDENT = uuid4()


def _raw(**over):
    raw = {
        "id": "l-1",
        "service": "payments",
        "timestamp": "2026-11-17T12:00:00Z",
        "severity": "error",
        "message": "Payment failed",
        "correlation_id": "pay-101",
    }
    raw.update(over)
    return raw


def test_field_mapping():
    result = normalize_logs(INCIDENT, [_raw()])
    assert not result.malformed
    ev = result.evidence[0]
    assert ev.source_type is SourceType.LOG
    assert ev.incident_id == INCIDENT
    assert ev.service == "payments"
    assert ev.timestamp == datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
    assert ev.description == "Payment failed"
    assert ev.attributes["level"] == "ERROR"
    assert ev.attributes["correlation_id"] == "pay-101"


def test_normalizes_simulated_events():
    raws = [e.model_dump() | {"environment": e.environment} for e in EVENTS]
    result = normalize_logs(INCIDENT, raws)
    assert len(result.evidence) == len(EVENTS)
    assert not result.malformed
    assert result.evidence[0].attributes["level"] == "INFO"


def test_reference_resolves_to_original():
    raws = [_raw(), _raw(id="l-2", message="other")]
    result = normalize_logs(INCIDENT, raws)
    for ev, raw in zip(result.evidence, raws):
        assert resolve_log_reference(ev.source_reference, raws) is raw
    assert resolve_log_reference("logs/payments/nope", raws) is None


def test_malformed_logs_reported_not_dropped():
    records = [
        _raw(),
        "garbage",
        _raw(id="bad-ts", timestamp="not a time"),
        _raw(id="naive", timestamp="2026-11-17T12:00:00"),
        _raw(id="no-msg", message=" "),
        {k: v for k, v in _raw(id="no-sev").items() if k != "severity"},
        _raw(id=None),
    ]
    result = normalize_logs(INCIDENT, records)
    assert len(result.evidence) == 1
    assert [m.index for m in result.malformed] == [1, 2, 3, 4, 5, 6]
    assert result.malformed[1].log_id == "bad-ts"
    assert all(m.reason for m in result.malformed)
