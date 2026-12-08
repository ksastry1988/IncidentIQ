import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from mcp import types

from app.db.models import InvestigationQueueRecord, InvestigationRecord
from app.investigations.queue import InvestigationQueue
from app.investigations.repository import InvestigationRepository
from app.investigations.state import InvestigationState
from app.worker.client import InvestigationToolClient, ToolCallError
from app.worker.executor import ToolExecutionPolicy
from app.worker.runner import process_claim
from tests.test_incident_api import api_client, incident_payload  # noqa: F401


class FakeEnvelope:
    def model_dump(self, mode):
        return {"status": "ok", "items": []}


class FakeClient:
    def __init__(self, calls, fail_metrics):
        self.calls = calls
        self.fail_metrics = fail_metrics

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def logs(self, **arguments):
        return await self._call("logs", arguments)

    async def metrics(self, **arguments):
        return await self._call("metrics", arguments)

    async def deployments(self, **arguments):
        return await self._call("deployments", arguments)

    async def dependencies(self, **arguments):
        return await self._call("dependencies", arguments)

    async def _call(self, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == "metrics" and self.fail_metrics[0]:
            self.fail_metrics[0] = False
            raise RuntimeError("simulated worker crash")
        return FakeEnvelope()


class TransientFailureClient(FakeClient):
    async def metrics(self, **arguments):
        self.calls.append(("metrics", arguments))
        if self.fail_metrics[0]:
            self.fail_metrics[0] -= 1
            raise ToolCallError("metrics", "source_error")
        return FakeEnvelope()


@pytest.fixture
def incident_id(api_client, incident_payload):
    client, _ = api_client
    response = client.post(
        "/api/v1/incidents",
        json=incident_payload,
        headers={"Idempotency-Key": "worker-test-incident"},
    )
    return response.json()["incident_id"]


@pytest.mark.asyncio
async def test_worker_resumes_after_expired_claim_without_repeating_evidence(
    api_client, incident_id
):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": "worker-resume"},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []
    fail_metrics = [True]
    client_factory = lambda: FakeClient(calls, fail_metrics)

    with session_factory() as session:
        queue = InvestigationQueue(session)
        claim = queue.claim_next()

    with pytest.raises(RuntimeError, match="simulated worker crash"):
        await process_claim(session_factory, claim, client_factory)

    with session_factory() as session:
        record = session.query(InvestigationQueueRecord).one()
        record.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        session.commit()
        retry = InvestigationQueue(session).claim_next(lease_seconds=1)

    await process_claim(session_factory, retry, client_factory)

    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(investigation_id)
        executions = repository.list_tool_executions(investigation_id)
        assert investigation.state is InvestigationState.REPORT_READY
        assert investigation.tool_call_count == 5
        assert investigation.step_count == 4
        assert [execution.tool_name for execution in executions] == [
            "logs",
            "metrics",
            "deployments",
            "dependencies",
        ]
        assert [tool for tool, _ in calls].count("logs") == 1
        assert investigation.report["partial"] is False
        assert investigation.report["sources_succeeded"] == [
            "dependencies", "deployments", "logs", "metrics"
        ]
        assert InvestigationQueue(session).acknowledge(retry) is True
        assert InvestigationQueue(session).is_queued(investigation_id) is False


@pytest.mark.asyncio
async def test_worker_retries_transient_tool_errors(api_client, incident_id):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": "worker-retry"},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []
    failures_remaining = [2]

    def client_factory():
        return TransientFailureClient(calls, failures_remaining)

    with session_factory() as session:
        claim = InvestigationQueue(session).claim_next()

    await process_claim(
        session_factory, claim, client_factory,
        ToolExecutionPolicy(base_delay_seconds=0.001),
    )

    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(investigation_id)
        metrics = [
            execution
            for execution in repository.list_tool_executions(investigation_id)
            if execution.tool_name == "metrics"
        ]
    assert investigation.state is InvestigationState.REPORT_READY
    assert investigation.report["partial"] is False
    assert [execution.attempt for execution in metrics] == [1, 2, 3]
    assert [execution.status for execution in metrics] == [
        "FAILED",
        "FAILED",
        "SUCCEEDED",
    ]


@pytest.mark.parametrize(
    ("budget", "expected_tools", "expected_reason"),
    [
        ({"max_steps": 1}, [], "max_steps"),
        ({"max_tool_calls": 1}, ["logs"], "max_tool_calls"),
        ({"max_tokens": 1}, [], "max_tokens"),
        ({"max_duration_seconds": 1}, ["logs"], "max_duration_seconds"),
    ],
)
@pytest.mark.asyncio
async def test_worker_enforces_each_resource_budget(
    api_client, incident_id, budget, expected_tools, expected_reason
):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": f"budget-{expected_reason}"},
        json=budget,
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []

    class Client(FakeClient):
        async def logs(self, **arguments):
            if expected_reason == "max_duration_seconds":
                calls.append(("logs", arguments))
                await asyncio.sleep(1.05)
                return FakeEnvelope()
            return await super().logs(**arguments)

    def client_factory():
        return Client(calls, [False])

    if expected_reason == "max_tokens":
        with session_factory() as session:
            InvestigationRepository(session).add_usage(
                investigation_id, tokens=1
            )

    with session_factory() as session:
        claim = InvestigationQueue(session).claim_next()

    await process_claim(session_factory, claim, client_factory)

    with session_factory() as session:
        investigation = InvestigationRepository(session).get(investigation_id)
    assert investigation.state is InvestigationState.FAILED
    assert expected_reason in investigation.failure_reason
    assert [tool for tool, _ in calls] == expected_tools


@pytest.mark.asyncio
async def test_worker_checks_tool_call_budget_before_retry(api_client, incident_id):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": "budget-before-retry"},
        json={"max_tool_calls": 2},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []
    failures_remaining = [2]

    with session_factory() as session:
        claim = InvestigationQueue(session).claim_next()

    await process_claim(
        session_factory,
        claim,
        lambda: TransientFailureClient(calls, failures_remaining),
        ToolExecutionPolicy(base_delay_seconds=0.001),
    )

    with session_factory() as session:
        investigation = InvestigationRepository(session).get(investigation_id)
        executions = InvestigationRepository(session).list_tool_executions(
            investigation_id
        )
    assert investigation.state is InvestigationState.FAILED
    assert "max_tool_calls" in investigation.failure_reason
    assert [tool for tool, _ in calls] == ["logs", "metrics"]
    assert [(item.tool_name, item.attempt) for item in executions] == [
        ("logs", 1),
        ("metrics", 1),
    ]


@pytest.mark.parametrize("phase", ["initialization", "cleanup", "backoff", "final_tool"])
@pytest.mark.asyncio
async def test_investigation_deadline_covers_client_and_retries(api_client, incident_id, phase):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": f"deadline-{phase}"},
        json={"max_duration_seconds": 1},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []

    class Client(FakeClient):
        async def __aenter__(self):
            if phase == "initialization":
                await asyncio.sleep(2)
            return self

        async def __aexit__(self, *exc):
            if phase == "cleanup":
                await asyncio.sleep(2)

        async def _call(self, tool, arguments):
            calls.append((tool, arguments))
            if phase == "backoff":
                raise ToolCallError(tool, "source_error")
            if phase == "final_tool" and tool == "dependencies":
                await asyncio.sleep(2)
            return FakeEnvelope()

    with session_factory() as session:
        repository = InvestigationRepository(session)
        repository.transition(investigation_id, InvestigationState.PLANNING)
        repository.transition(investigation_id, InvestigationState.EVIDENCE_RETRIEVAL)
        record = session.get(InvestigationRecord, investigation_id)
        record.started_at = datetime.now(timezone.utc) - timedelta(seconds=0.6)
        session.commit()
        claim = InvestigationQueue(session).claim_next()

    await asyncio.wait_for(
        process_claim(
            session_factory, claim, lambda: Client(calls, [False]),
            ToolExecutionPolicy(base_delay_seconds=2, max_attempts=1 if phase == "final_tool" else 3),
        ),
        timeout=1.5,
    )
    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(investigation_id)
        executions = repository.list_tool_executions(investigation_id)
    assert investigation.state is InvestigationState.FAILED
    assert "max_duration_seconds" in investigation.failure_reason
    if phase == "backoff":
        assert [tool for tool, _ in calls] == ["logs"]
        assert len(executions) == 1
    if phase == "final_tool":
        assert [tool for tool, _ in calls] == list(("logs", "metrics", "deployments", "dependencies"))
        assert len(executions) == 3


@pytest.mark.parametrize("exhausted", ["duration", "tokens", None])
@pytest.mark.asyncio
async def test_resumed_rca_checks_budget_without_reserving_step(api_client, incident_id, exhausted):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": f"resume-rca-{exhausted}"},
        json={"max_duration_seconds": 10, "max_tokens": 1},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    with session_factory() as session:
        repository = InvestigationRepository(session)
        for state in (
            InvestigationState.PLANNING, InvestigationState.EVIDENCE_RETRIEVAL,
            InvestigationState.CORRELATION, InvestigationState.RCA_GENERATION,
        ):
            repository.transition(investigation_id, state)
        repository.add_usage(investigation_id, steps=4, tokens=1 if exhausted == "tokens" else 0)
        for name in ("logs", "metrics", "deployments", "dependencies"):
            repository.record_tool_execution(investigation_id, name, {}, "SUCCEEDED", result={})
        if exhausted == "duration":
            record = session.get(InvestigationRecord, investigation_id)
            record.started_at = datetime.now(timezone.utc) - timedelta(seconds=11)
            session.commit()
        claim = InvestigationQueue(session).claim_next()

    calls = []
    await process_claim(session_factory, claim, lambda: FakeClient(calls, [False]))
    with session_factory() as session:
        investigation = InvestigationRepository(session).get(investigation_id)
    assert calls == []
    assert investigation.step_count == 4
    if exhausted:
        assert investigation.state is InvestigationState.FAILED
        assert ("max_tokens" if exhausted == "tokens" else "max_duration_seconds") in investigation.failure_reason
    else:
        assert investigation.state is InvestigationState.REPORT_READY


@pytest.mark.asyncio
async def test_worker_records_client_failures_and_continues(api_client, incident_id):
    client, session_factory = api_client
    response = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": "worker-client-failures"},
    )
    investigation_id = UUID(response.json()["investigation_id"])
    calls = []

    async def call_tool(name, arguments):
        calls.append(name)
        if name == "logs":
            return types.CallToolResult(content=[], structured_content={})
        if name == "metrics":
            raise ConnectionError("disconnected")
        return types.CallToolResult(content=[], structured_content={
            "source": name, "tool": name, "service": arguments["service"],
            "environment": arguments["environment"], "query": {},
            "items": [], "truncated": False,
        })

    class Client(InvestigationToolClient):
        async def __aenter__(self):
            self._client = AsyncMock()
            self._client.call_tool.side_effect = call_tool
            return self

        async def __aexit__(self, *exc):
            self._client = None

    with session_factory() as session:
        claim = InvestigationQueue(session).claim_next()

    policy = ToolExecutionPolicy(max_attempts=2, base_delay_seconds=0.001)
    await process_claim(session_factory, claim, Client, policy)
    await process_claim(session_factory, claim, Client, policy)

    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(investigation_id)
        executions = repository.list_tool_executions(investigation_id)
        assert investigation.state is InvestigationState.PARTIAL_FAILURE
        assert investigation.report["partial"] is True
        assert investigation.report["sources_failed"] == {
            "logs": "validation_error", "metrics": "tool_error"
        }
        assert investigation.report["sources_succeeded"] == ["dependencies", "deployments"]
        assert investigation.tool_call_count == 6
        assert [(e.tool_name, e.attempt, e.error) for e in executions] == [
            ("logs", 1, "validation_error"),
            ("metrics", 1, "tool_error"),
            ("metrics", 2, "tool_error"),
            ("deployments", 1, None),
            ("dependencies", 1, None),
            ("logs", 2, "validation_error"),
        ]
    assert calls == ["logs", "metrics", "metrics", "deployments", "dependencies", "logs"]


@pytest.mark.asyncio
async def test_persistent_tool_failure_produces_partial_report_via_api(
    api_client, incident_id
):
    client, session_factory = api_client
    investigation_id = client.post(
        f"/api/v1/incidents/{incident_id}/investigations",
        headers={"Idempotency-Key": "worker-partial"},
    ).json()["investigation_id"]

    with session_factory() as session:
        claim = InvestigationQueue(session).claim_next()
    await process_claim(
        session_factory, claim, lambda: TransientFailureClient([], [99]),
        ToolExecutionPolicy(max_attempts=2, base_delay_seconds=0.001),
    )

    body = client.get(f"/api/v1/investigations/{investigation_id}").json()
    assert body["status"] == "PARTIAL_FAILURE"
    assert body["report_available"] is True
    assert body["report"]["partial"] is True
    assert body["report"]["sources_failed"] == {"metrics": "source_error"}
    assert "metrics" in body["failure_reason"] or "source_error" in body["failure_reason"]
