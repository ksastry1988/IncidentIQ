"""Resilient execution of a single investigation tool call.

Transient failures are retried with exponential backoff up to a maximum number
of attempts, each attempt runs under a per-tool timeout, and every attempt is
reported to a callback so it can be persisted. A persistent failure is returned
as a `FAILED` outcome rather than raised, so it never aborts other tools.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio

from app.worker.client import ToolCallError

RETRYABLE_ERRORS = frozenset({"timeout", "source_error", "tool_error"})
DEFAULT_TOOL_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class ToolExecutionPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 1.0
    backoff_factor: float = 2.0
    max_delay_seconds: float = 30.0
    default_timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    timeouts: dict[str, float] = field(default_factory=dict)

    def timeout_for(self, tool: str) -> float:
        return self.timeouts.get(tool, self.default_timeout_seconds)

    def delay_after(self, attempt: int) -> float:
        """Backoff before the attempt following `attempt` (1-based)."""
        delay = self.base_delay_seconds * self.backoff_factor ** (attempt - 1)
        return min(delay, self.max_delay_seconds)


@dataclass
class ToolOutcome:
    tool: str
    attempts: int
    envelope: Any = None
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.error is None


AttemptRecorder = Callable[[int, Any, str | None], None]
AttemptGuard = Callable[[], float]


async def execute_tool(
    tool: str,
    call: Callable[[], Awaitable[Any]],
    policy: ToolExecutionPolicy,
    *,
    first_attempt: int = 1,
    record: AttemptRecorder | None = None,
    before_attempt: AttemptGuard | None = None,
) -> ToolOutcome:
    """Run `call` with timeout and retries; `record(attempt, envelope, error)` persists each attempt."""
    attempt = first_attempt
    timeout = policy.timeout_for(tool)
    while True:
        if before_attempt is not None:
            timeout = min(timeout, before_attempt())
        envelope: Any = None
        error: str | None = None
        try:
            with anyio.fail_after(timeout):
                envelope = await call()
        except TimeoutError:
            error = "timeout"
        except ToolCallError as exc:
            error = exc.error
        if record is not None:
            record(attempt, envelope, error)
        if error is None:
            return ToolOutcome(tool, attempt, envelope=envelope)
        if error not in RETRYABLE_ERRORS or attempt >= policy.max_attempts:
            return ToolOutcome(tool, attempt, error=error)
        await anyio.sleep(policy.delay_after(attempt - first_attempt + 1))
        attempt += 1
