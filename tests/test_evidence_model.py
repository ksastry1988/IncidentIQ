from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.evidence.models import Evidence, SourceType, make_evidence_id

INCIDENT = uuid4()


def _data(**over):
    data = {
        "evidence_id": "ev-1",
        "incident_id": INCIDENT,
        "source_type": "LOG",
        "service": "payments",
        "timestamp": datetime(2026, 11, 17, tzinfo=timezone.utc),
        "description": "error spike",
        "source_reference": "logs/payments/1",
        "attributes": {"level": "ERROR"},
    }
    data.update(over)
    return data


@pytest.mark.parametrize("source_type", list(SourceType))
def test_valid_record_per_source_type(source_type):
    ev = Evidence.model_validate(_data(source_type=source_type.value))
    assert ev.source_type is source_type
    assert ev.attributes == {"level": "ERROR"}


@pytest.mark.parametrize(
    "field",
    ["evidence_id", "incident_id", "source_type", "service", "timestamp", "description", "source_reference"],
)
def test_missing_required_field_fails(field):
    data = _data()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        Evidence.model_validate(data)


@pytest.mark.parametrize("field", ["evidence_id", "service", "description", "source_reference"])
@pytest.mark.parametrize("value", ["", "   "])
def test_blank_field_fails(field, value):
    with pytest.raises(ValidationError, match=field):
        Evidence.model_validate(_data(**{field: value}))


def test_unknown_source_type_fails():
    with pytest.raises(ValidationError, match="source_type"):
        Evidence.model_validate(_data(source_type="TRACE"))


def test_naive_timestamp_fails():
    with pytest.raises(ValidationError, match="timestamp"):
        Evidence.model_validate(_data(timestamp=datetime(2026, 11, 17)))


def test_attributes_default_empty():
    data = _data()
    del data["attributes"]
    assert Evidence.model_validate(data).attributes == {}


@pytest.mark.parametrize("attributes", [None, {}, {"level": "ERROR"}])
def test_build_attributes(attributes):
    kwargs = {k: v for k, v in _data().items() if k not in ("evidence_id", "attributes")}
    assert Evidence.build(**kwargs, attributes=attributes).attributes == ({} if attributes is None else attributes)
    assert Evidence.build(**kwargs).attributes == {}


@pytest.mark.parametrize("attributes", [[], "", False, 0])
def test_build_rejects_invalid_falsy_attributes(attributes):
    kwargs = {k: v for k, v in _data().items() if k not in ("evidence_id", "attributes")}
    with pytest.raises(ValidationError, match="attributes"):
        Evidence.build(**kwargs, attributes=attributes)


def test_evidence_ids_stable_and_unique():
    kwargs = {k: v for k, v in _data().items() if k != "evidence_id"}
    kwargs["source_type"] = SourceType.LOG
    a, b = Evidence.build(**kwargs), Evidence.build(**kwargs)
    assert a.evidence_id == b.evidence_id
    other = Evidence.build(**{**kwargs, "source_reference": "logs/payments/2"})
    assert other.evidence_id != a.evidence_id
    assert make_evidence_id(INCIDENT, SourceType.METRIC, "logs/payments/1") != a.evidence_id
    assert make_evidence_id(uuid4(), SourceType.LOG, "logs/payments/1") != a.evidence_id
