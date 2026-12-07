from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.db.models import InvestigationQueueRecord
from app.investigations.queue import InvestigationQueue
from app.investigations.repository import InvestigationRepository
from app.investigations.state import InvestigationState as S
from tests.test_incident_api import api_client, incident_payload  # noqa: F401


@pytest.fixture
def incident_id(api_client, incident_payload):  # noqa: F811
    client, _ = api_client
    response = client.post(
        "/api/v1/incidents", json=incident_payload, headers={"Idempotency-Key": "inc-1"}
    )
    return response.json()["incident_id"]


def start(client, incident_id, key="inv-1", budgets=None):
    arguments = {"headers": {"Idempotency-Key": key}}
    if budgets is not None:
        arguments["json"] = budgets
    return client.post(
        f"/api/v1/incidents/{incident_id}/investigations", **arguments
    )


def test_post_returns_id_immediately_and_queues_work(api_client, incident_id):
    client, session_factory = api_client

    response = start(client, incident_id)

    assert response.status_code == 202
    body = response.json()
    assert body["incident_id"] == incident_id
    assert body["status"] == "INITIALIZED"
    with session_factory() as session:
        queue = InvestigationQueue(session)
        assert queue.claim_next() is not None
        assert queue.claim_next() is None


def test_duplicate_post_returns_same_investigation_without_requeue(
    api_client, incident_id
):
    client, session_factory = api_client

    first = start(client, incident_id)
    second = start(client, incident_id)
    other = start(client, incident_id, key="inv-2")

    assert second.status_code == 200
    assert second.json()["investigation_id"] == first.json()["investigation_id"]
    assert other.json()["investigation_id"] != first.json()["investigation_id"]
    with session_factory() as session:
        assert session.query(InvestigationQueueRecord).count() == 2


def test_same_key_on_different_incidents_is_distinct(
    api_client, incident_id, incident_payload  # noqa: F811
):
    client, _ = api_client
    other_incident = client.post(
        "/api/v1/incidents", json=incident_payload, headers={"Idempotency-Key": "inc-2"}
    ).json()["incident_id"]

    a = start(client, incident_id)
    b = start(client, other_incident)

    assert a.json()["investigation_id"] != b.json()["investigation_id"]


def test_post_requires_idempotency_key(api_client, incident_id):
    client, _ = api_client
    response = client.post(f"/api/v1/incidents/{incident_id}/investigations")
    assert response.status_code == 422


def test_post_persists_configured_resource_budgets(api_client, incident_id):
    client, session_factory = api_client
    budgets = {
        "max_steps": 7,
        "max_tool_calls": 9,
        "max_tokens": 1234,
        "max_duration_seconds": 45,
    }

    response = start(client, incident_id, budgets=budgets)

    assert response.status_code == 202
    investigation_id = UUID(response.json()["investigation_id"])
    with session_factory() as session:
        investigation = InvestigationRepository(session).get(investigation_id)
    assert (
        investigation.max_steps,
        investigation.max_tool_calls,
        investigation.max_tokens,
        investigation.max_duration_seconds,
    ) == (7, 9, 1234, 45)
    execution_state = client.get(
        f"/api/v1/investigations/{investigation_id}"
    ).json()["execution_state"]
    assert {
        key: execution_state[key]
        for key in budgets
    } == budgets


def test_post_rejects_nonpositive_resource_budgets(api_client, incident_id):
    client, _ = api_client
    response = start(client, incident_id, budgets={"max_steps": 0})

    assert response.status_code == 422


def test_post_unknown_incident_returns_404(api_client):
    client, _ = api_client
    response = start(client, uuid4())
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "incident_not_found"


def test_get_returns_persisted_status(api_client, incident_id):
    client, session_factory = api_client
    investigation_id = start(client, incident_id).json()["investigation_id"]

    body = client.get(f"/api/v1/investigations/{investigation_id}").json()

    assert body["investigation_id"] == investigation_id
    assert body["incident_id"] == incident_id
    assert body["status"] == "INITIALIZED"
    assert body["execution_state"]["terminal"] is False
    assert body["execution_state"]["step_count"] == 0
    assert body["evidence_available"] is False
    assert body["report_available"] is False


def test_get_reflects_evidence_and_report_availability(api_client, incident_id):
    client, session_factory = api_client
    investigation_id = start(client, incident_id).json()["investigation_id"]
    from uuid import UUID

    with session_factory() as session:
        repo = InvestigationRepository(session)
        iid = UUID(investigation_id)
        repo.transition(iid, S.PLANNING)
        repo.transition(iid, S.EVIDENCE_RETRIEVAL)
        repo.record_tool_execution(iid, "get_logs", {}, "SUCCEEDED", result={"a": 1})
        repo.add_usage(iid, steps=2, tool_calls=1)

    body = client.get(f"/api/v1/investigations/{investigation_id}").json()
    assert body["status"] == "EVIDENCE_RETRIEVAL"
    assert body["evidence_available"] is True
    assert body["report_available"] is False
    assert body["execution_state"]["step_count"] == 2

    with session_factory() as session:
        repo = InvestigationRepository(session)
        iid = UUID(investigation_id)
        for state in (S.CORRELATION, S.RCA_GENERATION, S.REPORT_READY):
            repo.transition(iid, state)

    body = client.get(f"/api/v1/investigations/{investigation_id}").json()
    assert body["report_available"] is True
    assert body["execution_state"]["terminal"] is True
    assert body["completed_at"] is not None


def test_get_unknown_investigation_returns_404(api_client):
    client, _ = api_client
    response = client.get(f"/api/v1/investigations/{uuid4()}")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "investigation_not_found"


def test_get_malformed_id_returns_422(api_client):
    client, _ = api_client
    assert client.get("/api/v1/investigations/not-a-uuid").status_code == 422


def test_enqueue_is_idempotent_and_claim_is_exclusive(api_client, incident_id):
    client, session_factory = api_client
    from uuid import UUID

    investigation_id = UUID(start(client, incident_id).json()["investigation_id"])
    with session_factory() as session:
        queue = InvestigationQueue(session)
        assert queue.enqueue(investigation_id) is False
        claim = queue.claim_next()
        assert claim.investigation_id == investigation_id
        assert queue.claim_next() is None
        assert queue.enqueue(investigation_id) is False


def test_expired_claim_is_reclaimed_and_old_owner_cannot_ack(
    api_client, incident_id
):
    client, session_factory = api_client
    investigation_id = UUID(
        start(client, incident_id, "lease").json()["investigation_id"]
    )
    with session_factory() as session:
        queue = InvestigationQueue(session)
        first_claim = queue.claim_next()
        assert queue.claim_next(lease_seconds=1) is None
        record = session.query(InvestigationQueueRecord).one()
        record.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        session.commit()

        second_claim = queue.claim_next(lease_seconds=1)

        assert second_claim.investigation_id == investigation_id
        assert second_claim.token != first_claim.token
        assert queue.acknowledge(first_claim) is False
        assert queue.renew(second_claim) is True
        assert queue.acknowledge(second_claim) is True
        assert queue.is_queued(investigation_id) is False
