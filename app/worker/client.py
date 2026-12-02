"""MCP client used by the investigation worker to call the read-only tools.

By default the client launches the MCP server as a stdio subprocess
(`python -m app.investigation_tools.server`). Any other `mcp.Client` target, such
as an in-process `Server`, can be supplied for tests.
"""
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import anyio
import httpx2
from mcp import Client, MCPError, StdioServerParameters, types
from pydantic import ValidationError

from app.investigation_tools.schemas import ResultEnvelope, ToolName

_TOOLS = tuple(t.value for t in ToolName)


class ToolCallError(Exception):
    """A tool call that returned an error result (distinct from an empty success)."""

    def __init__(
        self,
        tool: str,
        error: str,
        *,
        source: str | None = None,
        field: str | None = None,
        message: str = "",
        validation_errors: list[Any] | None = None,
    ) -> None:
        super().__init__(f"{tool}: {error}" + (f" ({message})" if message else ""))
        self.tool = tool
        self.error = error
        self.source = source
        self.field = field
        self.message = message
        self.validation_errors = validation_errors or []


@dataclass
class InvestigationResult:
    """Outcome of querying all four tools; one failing tool does not hide the others."""

    envelopes: dict[str, ResultEnvelope] = field(default_factory=dict)
    errors: dict[str, ToolCallError] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not self.errors


def _isoformat(value: datetime | str) -> str:
    return value.isoformat() if isinstance(value, datetime) else value


class InvestigationToolClient:
    def __init__(self, target: Any = None, *, read_timeout_seconds: float | None = None) -> None:
        self._target = target or StdioServerParameters(
            command=sys.executable, args=["-m", "app.investigation_tools.server"]
        )
        self._read_timeout = read_timeout_seconds
        self._client: Client | None = None

    async def __aenter__(self) -> "InvestigationToolClient":
        self._client = Client(self._target, read_timeout_seconds=self._read_timeout)
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.__aexit__(*exc)

    async def list_tools(self) -> list[types.Tool]:
        return list((await self._require().list_tools()).tools)

    async def call(self, tool: str, arguments: dict[str, Any]) -> ResultEnvelope:
        """Call a tool; raise `ToolCallError` for error results."""
        client = self._require()
        try:
            result = await client.call_tool(tool, arguments)
        except MCPError as exc:
            if exc.code == types.REQUEST_TIMEOUT:
                error = "timeout"
            elif exc.code in (types.CONNECTION_CLOSED, types.INTERNAL_ERROR):
                error = "tool_error"
            else:
                error = "protocol_error"
            raise ToolCallError(tool, error) from exc
        except (TimeoutError, httpx2.TimeoutException) as exc:
            raise ToolCallError(tool, "timeout") from exc
        except (OSError, anyio.BrokenResourceError, anyio.ClosedResourceError,
                anyio.EndOfStream, httpx2.TransportError) as exc:
            raise ToolCallError(tool, "tool_error") from exc
        except ValidationError as exc:
            raise ToolCallError(tool, "validation_error") from exc
        except RuntimeError as exc:
            if not str(exc).startswith((
                f"Tool {tool} has an output schema but did not return structured content",
                f"Invalid schema for tool {tool}:",
                f"Invalid structured content returned by tool {tool}:",
            )):
                raise
            raise ToolCallError(tool, "validation_error") from exc
        data = result.structured_content or {}
        if result.is_error:
            text = next((c.text for c in result.content if isinstance(c, types.TextContent)), "")
            raise ToolCallError(
                tool,
                data.get("error") or ("validation_error" if "validation_errors" in data else "tool_error"),
                source=data.get("source"),
                field=data.get("field"),
                message=text,
                validation_errors=data.get("validation_errors"),
            )
        try:
            return ResultEnvelope.model_validate(data)
        except ValidationError as exc:
            raise ToolCallError(tool, "validation_error") from exc

    async def logs(
        self,
        service: str,
        environment: str,
        start: datetime | str,
        end: datetime | str,
        *,
        severity: str | None = None,
        error_pattern: str | None = None,
        correlation_id: str | None = None,
        limit: int | None = None,
    ) -> ResultEnvelope:
        return await self._ranged(
            "logs", service, environment, start, end, limit,
            severity=severity, error_pattern=error_pattern, correlation_id=correlation_id,
        )

    async def metrics(
        self, service: str, environment: str, start: datetime | str, end: datetime | str,
        *, limit: int | None = None,
    ) -> ResultEnvelope:
        return await self._ranged("metrics", service, environment, start, end, limit)

    async def deployments(
        self, service: str, environment: str, start: datetime | str, end: datetime | str,
        *, limit: int | None = None,
    ) -> ResultEnvelope:
        return await self._ranged("deployments", service, environment, start, end, limit)

    async def dependencies(
        self, service: str, environment: str, *, limit: int | None = None
    ) -> ResultEnvelope:
        return await self.call("dependencies", _args(service, environment, limit))

    async def investigate(
        self, service: str, environment: str, start: datetime | str, end: datetime | str
    ) -> InvestigationResult:
        """Query all four tools concurrently, collecting envelopes and per-tool errors."""
        outcome = InvestigationResult()
        calls = {
            "logs": lambda: self.logs(service, environment, start, end),
            "metrics": lambda: self.metrics(service, environment, start, end),
            "deployments": lambda: self.deployments(service, environment, start, end),
            "dependencies": lambda: self.dependencies(service, environment),
        }

        async def run(name: str) -> None:
            try:
                outcome.envelopes[name] = await calls[name]()
            except ToolCallError as exc:
                outcome.errors[name] = exc

        async with anyio.create_task_group() as tg:
            for name in _TOOLS:
                tg.start_soon(run, name)
        outcome.envelopes = {n: outcome.envelopes[n] for n in _TOOLS if n in outcome.envelopes}
        return outcome

    async def _ranged(
        self, tool: str, service: str, environment: str, start: datetime | str,
        end: datetime | str, limit: int | None, **extra: Any,
    ) -> ResultEnvelope:
        args = _args(service, environment, limit)
        args.update(start=_isoformat(start), end=_isoformat(end))
        args.update({k: v for k, v in extra.items() if v is not None})
        return await self.call(tool, args)

    def _require(self) -> Client:
        if self._client is None:
            raise RuntimeError("InvestigationToolClient must be used as an async context manager")
        return self._client


def _args(service: str, environment: str, limit: int | None) -> dict[str, Any]:
    args: dict[str, Any] = {"service": service, "environment": environment}
    if limit is not None:
        args["limit"] = limit
    return args
