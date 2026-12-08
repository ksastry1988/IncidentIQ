import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import anyio
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.session import create_database_engine, create_session_factory
from app.incidents.repository import IncidentRepository
from app.investigations.queue import DEFAULT_LEASE_SECONDS, InvestigationQueue, QueueClaim
from app.investigations.repository import (
    InvestigationRepository,
    ResourceLimitExceeded,
)
from app.investigations.state import InvestigationState as State
from app.worker.client import InvestigationToolClient
from app.worker.report import build_report
from app.worker.executor import ToolExecutionPolicy, execute_tool

logger = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 1
_HEARTBEAT_INTERVAL_SECONDS = DEFAULT_LEASE_SECONDS / 3
_WINDOW = timedelta(hours=1)
_TOOL_NAMES = ("logs", "metrics", "deployments", "dependencies")
_SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS"}


async def process_claim(
    session_factory: sessionmaker[Session],
    claim: QueueClaim,
    client_factory: Callable[[], Any] = InvestigationToolClient,
    policy: ToolExecutionPolicy = ToolExecutionPolicy(),
) -> None:
    max_attempts = policy.max_attempts
    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(claim.investigation_id)
        if investigation is None:
            raise RuntimeError("Queued investigation or its incident no longer exists")
        incident = IncidentRepository(session).get(investigation.incident_id)
        if incident is None:
            raise RuntimeError("Queued investigation or its incident no longer exists")
        previous_executions = repository.list_tool_executions(investigation.id)
        completed_tools = {
            execution.tool_name
            for execution in previous_executions
            if execution.status in _SUCCESS_STATUSES
        }
        attempts = {
            name: 1 + sum(
                execution.tool_name == name for execution in previous_executions
            )
            for name in _TOOL_NAMES
        }
        latest_execution = {
            execution.tool_name: execution
            for execution in previous_executions
            if execution.tool_name in _TOOL_NAMES
        }
        completed_tools.update(
            name
            for name, execution in latest_execution.items()
            if execution.status not in _SUCCESS_STATUSES
            and attempts[name] > max_attempts
        )
        state = investigation.state
        if state is State.INITIALIZED:
            if not _enter_step(repository, investigation.id, State.PLANNING):
                return
            state = State.PLANNING
        if state is State.PLANNING:
            if not _enter_step(repository, investigation.id, State.EVIDENCE_RETRIEVAL):
                return
            state = State.EVIDENCE_RETRIEVAL
        elif state in (State.RETRYING, State.PARTIAL_FAILURE):
            if state is State.PARTIAL_FAILURE:
                repository.transition(investigation.id, State.RETRYING)
            if not _enter_step(repository, investigation.id, State.EVIDENCE_RETRIEVAL):
                return
            state = State.EVIDENCE_RETRIEVAL
        elif state in (State.REPORT_READY, State.FAILED):
            return

        try:
            remaining_seconds = repository.check_budget(investigation.id)
        except ResourceLimitExceeded as exc:
            repository.transition(investigation.id, State.FAILED, str(exc))
            return

    detected_at = incident.detected_at
    if detected_at.tzinfo is None:
        detected_at = detected_at.replace(tzinfo=timezone.utc)
    start, end = detected_at - _WINDOW, detected_at + _WINDOW
    deadline = None
    try:
        with anyio.fail_after(remaining_seconds) as deadline:
            async with client_factory() as client:
                for name in _TOOL_NAMES:
                    if name in completed_tools:
                        continue
                    arguments: dict[str, Any] = {
                        "service": incident.service,
                        "environment": incident.environment,
                    }
                    if name != "dependencies":
                        arguments.update(start=start.isoformat(), end=end.isoformat())

                    def record(
                        attempt: int, envelope: Any, error: str | None, name: str = name,
                        arguments: dict[str, Any] = arguments,
                    ) -> None:
                        with session_factory() as session:
                            repository = InvestigationRepository(session)
                            repository.record_tool_execution(
                                claim.investigation_id,
                                name,
                                arguments,
                                "FAILED" if error else "SUCCEEDED",
                                attempt=attempt,
                                result=None if error else envelope.model_dump(mode="json"),
                                error=error,
                            )

                    def reserve_attempt() -> float:
                        with session_factory() as session:
                            return InvestigationRepository(session).reserve_tool_attempt(
                                claim.investigation_id
                            )

                    await execute_tool(
                        name,
                        lambda name=name, arguments=arguments: getattr(client, name)(**arguments),
                        policy,
                        first_attempt=attempts[name],
                        record=record,
                        before_attempt=reserve_attempt,
                    )
    except TimeoutError:
        if deadline is None or not deadline.cancel_called:
            raise
        _fail_budget(
            session_factory, claim.investigation_id,
            f"Resource budget exceeded: max_duration_seconds "
            f"({investigation.max_duration_seconds})",
        )
        return
    except ResourceLimitExceeded as exc:
        _fail_budget(session_factory, claim.investigation_id, str(exc))
        return

    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(claim.investigation_id)
        try:
            repository.check_budget(investigation.id)
        except ResourceLimitExceeded as exc:
            repository.transition(investigation.id, State.FAILED, str(exc))
            return
        executions = repository.list_tool_executions(claim.investigation_id)
        latest_execution = {
            execution.tool_name: execution
            for execution in executions
            if execution.tool_name in _TOOL_NAMES
        }
        failures = [
            execution.error
            for execution in latest_execution.values()
            if execution.status not in _SUCCESS_STATUSES
        ]
        if failures:
            repository.save_report(
                investigation.id, build_report(executions, _TOOL_NAMES, partial=True)
            )
            repository.transition(
                investigation.id,
                State.PARTIAL_FAILURE,
                "Investigation tools failed: " + ", ".join(sorted(set(failures))),
            )
            return
        state = investigation.state
        if state is State.EVIDENCE_RETRIEVAL:
            if not _enter_step(repository, investigation.id, State.CORRELATION):
                return
            state = State.CORRELATION
        if state is State.CORRELATION:
            if not _enter_step(repository, investigation.id, State.RCA_GENERATION):
                return
            state = State.RCA_GENERATION
        if state is State.RCA_GENERATION:
            repository.save_report(
                investigation.id, build_report(executions, _TOOL_NAMES, partial=False)
            )
            repository.transition(investigation.id, State.REPORT_READY)


def _fail_budget(
    session_factory: sessionmaker[Session], investigation_id: UUID, reason: str
) -> None:
    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(investigation_id)
        if investigation.state not in (State.FAILED, State.REPORT_READY):
            repository.transition(investigation_id, State.FAILED, reason)


def _claim(session_factory: sessionmaker[Session]) -> QueueClaim | None:
    with session_factory() as session:
        return InvestigationQueue(session).claim_next()


def _renew(
    session_factory: sessionmaker[Session], claim: QueueClaim
) -> bool:
    with session_factory() as session:
        return InvestigationQueue(session).renew(claim)


def _acknowledge(session_factory: sessionmaker[Session], claim: QueueClaim) -> bool:
    with session_factory() as session:
        return InvestigationQueue(session).acknowledge(claim)


async def _process_with_lease(
    session_factory: sessionmaker[Session],
    claim: QueueClaim,
    client_factory: Callable[[], Any],
) -> bool:
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(
            _heartbeat, session_factory, claim, task_group.cancel_scope
        )
        try:
            await process_claim(session_factory, claim, client_factory)
        finally:
            task_group.cancel_scope.cancel()
    return _acknowledge(session_factory, claim)


def _enter_step(
    repository: InvestigationRepository,
    investigation_id: UUID,
    target: State,
) -> bool:
    try:
        repository.reserve_step(investigation_id)
    except ResourceLimitExceeded as exc:
        repository.transition(investigation_id, State.FAILED, str(exc))
        return False
    repository.transition(investigation_id, target)
    return True


async def _heartbeat(
    session_factory: sessionmaker[Session], claim: QueueClaim, cancel_scope: Any
) -> None:
    while True:
        await anyio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
        if not _renew(session_factory, claim):
            cancel_scope.cancel()
            return


async def run_queue_worker(
    database_url: str | None = None,
    client_factory: Callable[[], Any] = InvestigationToolClient,
) -> None:
    resolved_database_url = database_url or get_settings().database_url
    engine = create_database_engine(resolved_database_url)
    session_factory = create_session_factory(engine)
    try:
        while True:
            try:
                claim = _claim(session_factory)
            except Exception:
                logger.exception("Could not claim investigation work")
                await anyio.sleep(_POLL_INTERVAL_SECONDS)
                continue
            if claim is None:
                await anyio.sleep(_POLL_INTERVAL_SECONDS)
                continue
            try:
                acknowledged = await _process_with_lease(
                    session_factory, claim, client_factory
                )
                if not acknowledged:
                    logger.warning(
                        "Investigation worker lost its queue lease for %s",
                        claim.investigation_id,
                    )
            except Exception:
                logger.exception(
                    "Investigation processing failed; the queue lease will expire",
                    extra={"investigation_id": str(claim.investigation_id)},
                )
    finally:
        engine.dispose()
