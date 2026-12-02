import json
"""End-to-end tests: the worker's MCP client against the payments deployment regression."""
import sys
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from mcp import MCPError, StdioServerParameters, types
from pydantic import ValidationError

from app.investigation_tools import ToolRegistry
from app.investigation_tools.access import AccessPolicy
from app.investigation_tools.adapters import (
    DependenciesAdapter,
    DeploymentsAdapter,
    LogsAdapter,
    MetricsAdapter,
)
from app.investigation_tools.redaction import Redactor
from app.investigation_tools.schemas import ResultEnvelope
from app.investigation_tools.server import create_server
from app.worker import InvestigationToolClient, ToolCallError

START = datetime(2026, 11, 17, 11, 0, tzinfo=timezone.utc)
END = datetime(2026, 11, 17, 13, 0, tzinfo=timezone.utc)
SOURCES = {
    "logs": "simulated-logs",
    "metrics": "simulated-metrics",
    "deployments": "simulated-deployments",
    "dependencies": "simulated-dependencies",
}


def client_for(registry=None):
    return InvestigationToolClient(create_server(registry))


async def test_payments_regression_through_all_four_tools():
    async with client_for() as client:
        assert {t.name for t in await client.list_tools()} == set(SOURCES)
        result = await client.investigate("payments", "production", START, END)

    assert result.complete
    assert list(result.envelopes) == list(SOURCES)
    for name, envelope in result.envelopes.items():
        assert envelope.status == "ok"
        assert envelope.source == SOURCES[name]
        assert envelope.tool == name
        assert (envelope.service, envelope.environment) == ("payments", "production")
        assert envelope.items and envelope.retrieved_at.tzinfo
    assert any("dep-1002" in str(d) for d in result.envelopes["deployments"].items)
    assert any(i.get("severity") == "ERROR" for i in result.envelopes["logs"].items)


async def test_stdio_subprocess_round_trip():
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "app.investigation_tools.server"]
    )
    async with InvestigationToolClient(params) as client:
        result = await client.investigate("payments", "production", START, END)
    assert result.complete
    assert {e.source for e in result.envelopes.values()} == set(SOURCES.values())


async def test_default_target_launches_server_subprocess():
    async with InvestigationToolClient() as client:
        envelope = await client.dependencies("checkout", "production")
    assert envelope.source == "simulated-dependencies"
    assert envelope.items


async def test_individual_tool_arguments_and_limit():
    async with client_for() as client:
        logs = await client.logs(
            "payments", "production", START.isoformat(), END.isoformat(),
            severity="ERROR", error_pattern="invalid configuration", limit=1,
        )
    assert len(logs.items) == 1 and logs.query["limit"] == 1
    assert logs.truncated in (True, False)


async def test_access_denied_is_raised_with_field():
    async with client_for() as client:
        with pytest.raises(ToolCallError) as exc:
            await client.dependencies("payments", "prod-eu")
    assert exc.value.error == "access_denied" and exc.value.field == "environment"


async def test_validation_error_is_raised():
    async with client_for() as client:
        with pytest.raises(ToolCallError) as exc:
            await client.logs("payments", "production", END, START)
    assert exc.value.error == "validation_error" and exc.value.validation_errors


async def test_unknown_tool_is_tool_error():
    async with client_for() as client:
        with pytest.raises(ToolCallError) as exc:
            await client.call("delete_logs", {})
    assert exc.value.error == "tool_error"


class SlowLogs(LogsAdapter):
    def fetch(self, params):
        time.sleep(1)
        return []


class BrokenLogs(LogsAdapter):
    def fetch(self, params):
        raise ConnectionError("db at 10.0.0.5 refused")


class LeakyLogs(LogsAdapter):
    def fetch(self, params):
        return [{"message": "failed", "password": "hunter2", "ts": "x"}]


def registry_with(logs, **kwargs):
    return ToolRegistry(
        adapters=[logs, MetricsAdapter(), DeploymentsAdapter(), DependenciesAdapter()],
        policy=AccessPolicy(["payments"], ["production"]),
        **kwargs,
    )


async def test_timeout_and_source_error_are_distinct_and_isolated():
    async with client_for(registry_with(SlowLogs(), timeout_seconds=0.1)) as client:
        with pytest.raises(ToolCallError) as exc:
            await client.logs("payments", "production", START, END)
        assert exc.value.error == "timeout" and exc.value.source == "simulated-logs"
        assert (await client.dependencies("payments", "production")).items

    async with client_for(registry_with(BrokenLogs())) as client:
        with pytest.raises(ToolCallError) as exc:
            await client.logs("payments", "production", START, END)
        assert exc.value.error == "source_error"
        assert "10.0.0.5" not in str(exc.value)


async def test_investigate_reports_partial_failure():
    async with client_for(registry_with(BrokenLogs())) as client:
        result = await client.investigate("payments", "production", START, END)
    assert not result.complete
    assert set(result.errors) == {"logs"}
    assert "dependencies" in result.envelopes


async def test_redaction_is_visible_through_client():
    async with client_for(registry_with(LeakyLogs(), redactor=Redactor())) as client:
        envelope = await client.logs("payments", "production", START, END)
    assert envelope.redacted and envelope.redaction_count >= 1
    assert "hunter2" not in str(envelope.items)


async def test_client_requires_context_manager():
    with pytest.raises(RuntimeError):
        await InvestigationToolClient(create_server()).dependencies("payments", "production")


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (ConnectionError("disconnected"), "tool_error"),
        (anyio.EndOfStream(), "tool_error"),
        (httpx2.ConnectError("disconnected"), "tool_error"),
        (httpx2.ReadTimeout("timed out"), "timeout"),
        (MCPError(types.CONNECTION_CLOSED, "disconnected"), "tool_error"),
        (MCPError(types.INTERNAL_ERROR, "server failure"), "tool_error"),
        (MCPError(types.REQUEST_TIMEOUT, "timed out"), "timeout"),
        (MCPError(types.INVALID_PARAMS, "bad request"), "protocol_error"),
        (RuntimeError("Invalid structured content returned by tool logs: invalid"), "validation_error"),
    ],
)
async def test_client_normalizes_expected_call_failures(failure, error):
    client = InvestigationToolClient()
    client._client = AsyncMock()
    client._client.call_tool.side_effect = failure
    with pytest.raises(ToolCallError) as exc:
        await client.call("logs", {})
    assert exc.value.error == error
    assert exc.value.message == ""


async def test_client_normalizes_invalid_response():
    client = InvestigationToolClient()
    client._client = AsyncMock()
    client._client.call_tool.return_value = types.CallToolResult(
        content=[], structured_content={"source": "logs"}
    )
    with pytest.raises(ToolCallError) as exc:
        await client.call("logs", {})
    assert exc.value.error == "validation_error"


async def test_client_normalizes_protocol_response_validation_error():
    client = InvestigationToolClient()
    client._client = AsyncMock()
    with pytest.raises(ValidationError) as validation:
        ResultEnvelope.model_validate({})
    client._client.call_tool.side_effect = validation.value
    with pytest.raises(ToolCallError) as exc:
        await client.call("logs", {})
    assert exc.value.error == "validation_error"


async def test_client_does_not_hide_programming_errors():
    client = InvestigationToolClient()
    client._client = AsyncMock()
    client._client.call_tool.side_effect = RuntimeError("programming error")
    with pytest.raises(RuntimeError, match="programming error"):
        await client.call("logs", {})


def test_cli_prints_envelopes_for_payments_scenario(capsys):
    from app.worker.__main__ import main

    assert main([]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {e["source"] for e in out["envelopes"].values()} == set(SOURCES.values())
    assert out["errors"] == {}


def test_cli_exits_nonzero_when_a_tool_fails(capsys):
    from app.worker.__main__ import main

    assert main(["--environment", "prod-eu"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert {e["error"] for e in out["errors"].values()} == {"access_denied"}
