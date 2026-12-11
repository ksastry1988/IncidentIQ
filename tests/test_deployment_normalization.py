from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.evidence.deployments import make_deployment_reference, normalize_deployments
from app.evidence.models import SourceType
from app.simulated_deployments.source import DEPLOYMENTS

INCIDENT = uuid4()


def _raw(**over):
    raw = {"deployment_id": "dep-1", "service": "payments", "version": "v1.2.3",
           "timestamp": datetime(2026, 11, 17, 12, tzinfo=timezone.utc),
           "status": "succeeded", "change_summary": "Reduce pool size"}
    raw.update(over)
    return raw


def test_sample_deployments_map_to_evidence():
    records = [d.model_dump() for d in DEPLOYMENTS]
    result = normalize_deployments(INCIDENT, records)
    assert not result.malformed
    assert len(result.evidence) == len(DEPLOYMENTS)
    for ev, dep in zip(result.evidence, DEPLOYMENTS):
        assert ev.source_type is SourceType.DEPLOYMENT
        assert ev.service == dep.service
        assert ev.timestamp == dep.timestamp
        assert ev.attributes["version"] == dep.version
        assert ev.attributes["change_description"] == dep.change_summary
        assert ev.attributes["status"] == dep.status.value
        assert dep.change_summary in ev.description


def test_provenance_and_incident_preserved():
    ev = normalize_deployments(INCIDENT, [_raw(extra="e")]).evidence[0]
    assert ev.incident_id == INCIDENT
    assert ev.source_reference == make_deployment_reference("payments", "dep-1")
    assert ev.attributes["deployment_id"] == "dep-1"
    assert ev.attributes["extra"] == "e"
    again = normalize_deployments(INCIDENT, [_raw()]).evidence[0]
    assert again.evidence_id == ev.evidence_id


def test_id_fallback_and_non_string_status():
    raw = _raw(status=None)
    del raw["deployment_id"]
    raw["id"] = "alt"
    ev = normalize_deployments(INCIDENT, [raw]).evidence[0]
    assert ev.source_reference.endswith("/alt")
    assert ev.attributes["status"] is None


@pytest.mark.parametrize("bad", ["not-a-date", None, "2026-11-17T12:00:00", 123])
def test_invalid_timestamp_rejected(bad):
    result = normalize_deployments(INCIDENT, [_raw(timestamp=bad)])
    assert result.evidence == []
    assert "timestamp" in result.malformed[0].reason
    assert result.malformed[0].deployment_id == "dep-1"


def test_malformed_reported_not_dropped():
    records = [_raw(), "x", _raw(version=""), _raw(service=None), _raw(change_summary=" "),
               {"id": 5}]
    result = normalize_deployments(INCIDENT, records)
    assert len(result.evidence) == 1
    assert [m.index for m in result.malformed] == [1, 2, 3, 4, 5]
    assert result.malformed[1].deployment_id == "dep-1"
    assert result.malformed[0].deployment_id is None
