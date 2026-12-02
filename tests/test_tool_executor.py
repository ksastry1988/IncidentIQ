import asyncio

import anyio
import pytest

from app.worker.client import ToolCallError
from app.worker.executor import ToolExecutionPolicy, execute_tool

FAST = ToolExecutionPolicy(base_delay_seconds=0.001, default_timeout_seconds=0.05)


def _failing_call(failures_before_success, error="source_error"):
    state = {"calls": 0}

    async def call():
        state["calls"] += 1
        if state["calls"] <= failures_before_success:
            raise ToolCallError("logs", error)
        return "ok"

    return call, state


@pytest.mark.asyncio
async def test_transient_failure_is_retried_and_every_attempt_recorded():
    call, state = _failing_call(2)
    records = []
    outcome = await execute_tool(
        "logs", call, FAST, record=lambda *a: records.append(a)
    )
    assert outcome.succeeded and outcome.envelope == "ok"
    assert state["calls"] == 3
    assert records == [(1, None, "source_error"), (2, None, "source_error"), (3, "ok", None)]


@pytest.mark.asyncio
async def test_persistent_failure_stops_at_max_attempts_without_raising():
    call, state = _failing_call(99)
    outcome = await execute_tool("logs", call, FAST)
    assert not outcome.succeeded and outcome.error == "source_error"
    assert state["calls"] == FAST.max_attempts


@pytest.mark.asyncio
async def test_non_retryable_failure_is_not_retried():
    call, state = _failing_call(99, "access_denied")
    outcome = await execute_tool("logs", call, FAST)
    assert outcome.error == "access_denied" and state["calls"] == 1


@pytest.mark.asyncio
async def test_per_tool_timeout_is_enforced_and_retried():
    calls = []

    async def slow():
        calls.append(1)
        await anyio.sleep(5)

    policy = ToolExecutionPolicy(
        max_attempts=2, base_delay_seconds=0.001, timeouts={"logs": 0.01}
    )
    outcome = await execute_tool("logs", slow, policy)
    assert outcome.error == "timeout" and len(calls) == 2


def test_backoff_is_exponential_and_capped():
    policy = ToolExecutionPolicy(base_delay_seconds=1, max_delay_seconds=3)
    assert [policy.delay_after(n) for n in (1, 2, 3, 4)] == [1, 2, 3, 3]


@pytest.mark.asyncio
async def test_cancellation_and_recording_failures_propagate():
    async def cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await execute_tool("logs", cancelled, FAST)

    def record(*args):
        raise OSError("database unavailable")

    call, _ = _failing_call(1)
    with pytest.raises(OSError, match="database unavailable"):
        await execute_tool("logs", call, FAST, record=record)
