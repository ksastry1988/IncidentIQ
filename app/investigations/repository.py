from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    InvestigationRecord,
    InvestigationTransitionRecord,
    ToolExecutionRecord,
)
from app.investigations.models import (
    Investigation,
    InvestigationCreate,
    StateTransition,
    ToolExecution,
)
from app.investigations.state import (
    TERMINAL_STATES,
    InvestigationState,
    validate_transition,
)


class InvestigationNotFoundError(Exception):
    pass


class ResourceLimitExceeded(Exception):
    pass


class InvestigationRepository:
    """Persistence for investigations, their transitions and tool executions."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create(self, data: InvestigationCreate) -> tuple[Investigation, bool]:
        """Create an investigation, or return the existing one for the same
        idempotency key. Returns (investigation, created)."""
        existing = self.get_by_idempotency_key(data.idempotency_key)
        if existing is not None:
            return existing, False
        record = InvestigationRecord(
            incident_id=data.incident_id,
            idempotency_key=data.idempotency_key,
            state=InvestigationState.INITIALIZED,
            max_steps=data.max_steps,
            max_tool_calls=data.max_tool_calls,
            max_tokens=data.max_tokens,
            max_duration_seconds=data.max_duration_seconds,
        )
        self._session.add(record)
        try:
            self._session.commit()
        except IntegrityError:
            # Lost a race with a concurrent duplicate request.
            self._session.rollback()
            existing = self.get_by_idempotency_key(data.idempotency_key)
            if existing is None:
                raise
            return existing, False
        self._session.refresh(record)
        return record.to_investigation(), True

    def get(self, investigation_id: UUID) -> Investigation | None:
        record = self._session.get(InvestigationRecord, investigation_id)
        return record.to_investigation() if record is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> Investigation | None:
        record = self._session.scalar(
            select(InvestigationRecord).where(
                InvestigationRecord.idempotency_key == idempotency_key
            )
        )
        return record.to_investigation() if record is not None else None

    def transition(
        self,
        investigation_id: UUID,
        target: InvestigationState,
        reason: str | None = None,
    ) -> Investigation:
        """Move to `target` if allowed, recording the transition atomically."""
        record = self._require(investigation_id)
        source = InvestigationState(record.state)
        validate_transition(source, target)
        now = datetime.now(timezone.utc)
        record.state = target
        record.updated_at = now
        if source is InvestigationState.INITIALIZED:
            record.started_at = now
        if target in TERMINAL_STATES:
            record.completed_at = now
        if target in (InvestigationState.FAILED, InvestigationState.PARTIAL_FAILURE):
            record.failure_reason = reason
        self._session.add(
            InvestigationTransitionRecord(
                investigation_id=investigation_id,
                from_state=source,
                to_state=target,
                reason=reason,
            )
        )
        self._session.commit()
        self._session.refresh(record)
        return record.to_investigation()

    def save_report(self, investigation_id: UUID, report: dict[str, Any]) -> None:
        record = self._require(investigation_id)
        record.report = report
        record.updated_at = datetime.now(timezone.utc)
        self._session.commit()

    def list_transitions(self, investigation_id: UUID) -> list[StateTransition]:
        records = self._session.scalars(
            select(InvestigationTransitionRecord)
            .where(InvestigationTransitionRecord.investigation_id == investigation_id)
            .order_by(InvestigationTransitionRecord.created_at)
        )
        return [r.to_transition() for r in records]

    def add_usage(
        self,
        investigation_id: UUID,
        steps: int = 0,
        tool_calls: int = 0,
        tokens: int = 0,
    ) -> Investigation:
        record = self._require(investigation_id)
        record.step_count += steps
        record.tool_call_count += tool_calls
        record.tokens_used += tokens
        record.updated_at = datetime.now(timezone.utc)
        self._session.commit()
        self._session.refresh(record)
        return record.to_investigation()

    def _check_time_and_tokens(self, record, now: datetime) -> float:
        remaining_seconds = float(record.max_duration_seconds)
        if record.started_at is not None:
            started_at = record.started_at
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            remaining_seconds -= (now - started_at).total_seconds()
            if remaining_seconds <= 0:
                raise ResourceLimitExceeded(
                    f"Resource budget exceeded: max_duration_seconds "
                    f"({record.max_duration_seconds})"
                )
        if record.tokens_used >= record.max_tokens:
            raise ResourceLimitExceeded(
                f"Resource budget exceeded: max_tokens ({record.max_tokens})"
            )
        return remaining_seconds

    def check_budget(self, investigation_id: UUID) -> float:
        return self._check_time_and_tokens(
            self._require(investigation_id), datetime.now(timezone.utc)
        )

    def reserve_step(
        self, investigation_id: UUID, now: datetime | None = None
    ) -> Investigation:
        """Check workflow budgets and persist one stage step before it starts."""
        record = self._require(investigation_id)
        now = now or datetime.now(timezone.utc)
        self._check_time_and_tokens(record, now)
        result = self._session.execute(
            update(InvestigationRecord)
            .where(
                InvestigationRecord.id == investigation_id,
                InvestigationRecord.step_count < InvestigationRecord.max_steps,
            )
            .values(
                step_count=InvestigationRecord.step_count + 1,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            raise ResourceLimitExceeded(
                f"Resource budget exceeded: max_steps ({record.max_steps})"
            )
        self._session.commit()
        self._session.refresh(record)
        return record.to_investigation()

    def reserve_tool_attempt(
        self, investigation_id: UUID, now: datetime | None = None
    ) -> float:
        """Check call budgets and persist usage before a tool attempt starts."""
        record = self._require(investigation_id)
        now = now or datetime.now(timezone.utc)
        remaining_seconds = self._check_time_and_tokens(record, now)
        result = self._session.execute(
            update(InvestigationRecord)
            .where(
                InvestigationRecord.id == investigation_id,
                InvestigationRecord.tool_call_count < InvestigationRecord.max_tool_calls,
            )
            .values(
                tool_call_count=InvestigationRecord.tool_call_count + 1,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            raise ResourceLimitExceeded(
                f"Resource budget exceeded: max_tool_calls ({record.max_tool_calls})"
            )
        self._session.commit()
        self._session.refresh(record)
        return remaining_seconds

    def record_tool_execution(
        self,
        investigation_id: UUID,
        tool_name: str,
        arguments: dict[str, Any],
        status: str,
        attempt: int = 1,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> ToolExecution:
        self._require(investigation_id)
        record = ToolExecutionRecord(
            investigation_id=investigation_id,
            tool_name=tool_name,
            arguments=arguments,
            status=status,
            attempt=attempt,
            result=result,
            error=error,
            completed_at=datetime.now(timezone.utc),
        )
        self._session.add(record)
        self._session.commit()
        self._session.refresh(record)
        return record.to_tool_execution()

    def list_tool_executions(self, investigation_id: UUID) -> list[ToolExecution]:
        records = self._session.scalars(
            select(ToolExecutionRecord)
            .where(ToolExecutionRecord.investigation_id == investigation_id)
            .order_by(ToolExecutionRecord.created_at)
        )
        return [r.to_tool_execution() for r in records]

    def _require(self, investigation_id: UUID) -> InvestigationRecord:
        record = self._session.get(InvestigationRecord, investigation_id)
        if record is None:
            raise InvestigationNotFoundError(str(investigation_id))
        return record
