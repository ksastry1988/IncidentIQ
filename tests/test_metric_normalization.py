from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.evidence.metrics import METRIC_UNITS, normalize_metrics, window_to_records
from app.evidence.models import SourceType
from app.simulated_metrics.source import MetricsWindow

INCIDENT = uuid4()
START = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
END = datetime(2026, 11, 17, 12, 30, tzinfo=timezone.utc)


def _raw(**over):
    raw = {"service": "payments", "metric": "p95_latency_ms", "value": 850.5,
           "unit": "ms", "window_start": START, "window_end": END}
    raw.update(over)
    return raw


def _window(**over):
    data = dict(start=START, end=END, sample_count=3, data_available=True, request_volume=900,
                p50_latency_ms=100.0, p95_latency_ms=400.0, p99_latency_ms=800.0,
                error_rate=2.5, cpu_percent=70.0, memory_percent=50.0)
    data.update(over)
    return MetricsWindow(**data)


def test_each_metric_type_maps():
    result = normalize_metrics(INCIDENT, window_to_records("payments", _window()))
    assert not result.malformed
    assert {e.attributes["metric"] for e in result.evidence} == set(METRIC_UNITS)
    for ev in result.evidence:
        assert ev.source_type is SourceType.METRIC
        assert ev.incident_id == INCIDENT
        assert ev.attributes["unit"] == METRIC_UNITS[ev.attributes["metric"]]
        assert ev.attributes["window_start"] == START.isoformat()
        assert ev.attributes["window_end"] == END.isoformat()
        assert ev.attributes["missing"] is False
    cpu = next(e for e in result.evidence if e.attributes["metric"] == "cpu_percent")
    assert cpu.attributes["value"] == 70.0


def test_provenance_preserved_and_distinct():
    result = normalize_metrics(INCIDENT, window_to_records("payments", _window()))
    refs = {e.source_reference for e in result.evidence}
    assert len(refs) == len(METRIC_UNITS)
    assert all(r.startswith("metrics/payments/") for r in refs)
    again = normalize_metrics(INCIDENT, window_to_records("payments", _window()))
    assert [e.evidence_id for e in again.evidence] == [e.evidence_id for e in result.evidence]


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
def test_missing_or_nan_flagged(value):
    ev = normalize_metrics(INCIDENT, [_raw(value=value)]).evidence[0]
    assert ev.attributes["missing"] is True
    assert ev.attributes["value"] is None
    assert "missing" in ev.description


def test_no_data_window_flags_all_missing():
    window = _window(data_available=False, sample_count=0, request_volume=None, p50_latency_ms=None,
                     p95_latency_ms=None, p99_latency_ms=None, error_rate=None,
                     cpu_percent=None, memory_percent=None)
    result = normalize_metrics(INCIDENT, window_to_records("payments", window))
    assert all(e.attributes["missing"] for e in result.evidence)


def test_malformed_reported():
    records = [_raw(), "x", _raw(metric=""), _raw(window_end=None), _raw(value="abc"),
               _raw(window_start=END, window_end=START)]
    result = normalize_metrics(INCIDENT, records)
    assert len(result.evidence) == 1
    assert [m.index for m in result.malformed] == [1, 2, 3, 4, 5]
