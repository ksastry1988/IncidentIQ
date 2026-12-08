from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.investigations.state import InvestigationState


@dataclass(frozen=True)
class Investigation:
    id: UUID
    incident_id: UUID
    idempotency_key: str
    state: InvestigationState
    step_count: int
    tool_call_count: int
    tokens_used: int
    max_steps: int
    max_tool_calls: int
    max_tokens: int
    max_duration_seconds: int
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    report: dict[str, Any] | None = None


@dataclass(frozen=True)
class InvestigationCreate:
    incident_id: UUID
    idempotency_key: str
    max_steps: int = 20
    max_tool_calls: int = 50
    max_tokens: int = 100_000
    max_duration_seconds: int = 300


@dataclass(frozen=True)
class StateTransition:
    id: UUID
    investigation_id: UUID
    from_state: InvestigationState
    to_state: InvestigationState
    reason: str | None
    created_at: datetime


@dataclass(frozen=True)
class ToolExecution:
    id: UUID
    investigation_id: UUID
    tool_name: str
    arguments: dict[str, Any]
    status: str
    attempt: int
    result: dict[str, Any] | None
    error: str | None
    created_at: datetime
    completed_at: datetime | None
