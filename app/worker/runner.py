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
from app.investigations.repository import InvestigationRepository
from app.investigations.state import InvestigationState as State
from app.worker.client import InvestigationToolClient, ToolCallError

logger = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 1
_HEARTBEAT_INTERVAL_SECONDS = DEFAULT_LEASE_SECONDS / 3
_WINDOW = timedelta(hours=1)
_TOOL_NAMES = ("logs", "metrics", "deployments", "dependencies")
_SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS"}
_RETRYABLE_ERRORS = {"timeout", "source_error", "tool_error"}
_MAX_TOOL_ATTEMPTS = 3


async def process_claim(
    session_factory: sessionmaker[Session],
    claim: QueueClaim,
    client_factory: Callable[[], Any] = InvestigationToolClient,
) -> None:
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
            and attempts[name] > _MAX_TOOL_ATTEMPTS
        )
        state = investigation.state
        if state is State.INITIALIZED:
            repository.transition(investigation.id, State.PLANNING)
            state = State.PLANNING
        if state is State.PLANNING:
            repository.transition(investigation.id, State.EVIDENCE_RETRIEVAL)
            state = State.EVIDENCE_RETRIEVAL
        elif state in (State.RETRYING, State.PARTIAL_FAILURE):
            if state is State.PARTIAL_FAILURE:
                repository.transition(investigation.id, State.RETRYING)
            repository.transition(investigation.id, State.EVIDENCE_RETRIEVAL)
            state = State.EVIDENCE_RETRIEVAL
        elif state in (State.REPORT_READY, State.FAILED):
            return

    detected_at = incident.detected_at
    if detected_at.tzinfo is None:
        detected_at = detected_at.replace(tzinfo=timezone.utc)
    start, end = detected_at - _WINDOW, detected_at + _WINDOW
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
            attempt = attempts[name]
            while attempt <= _MAX_TOOL_ATTEMPTS:
                try:
                    envelope = await getattr(client, name)(**arguments)
                except ToolCallError as exc:
                    result = None
                    status = "FAILED"
                    error = exc.error
                    retry = error in _RETRYABLE_ERRORS and attempt < _MAX_TOOL_ATTEMPTS
                else:
                    result = envelope.model_dump(mode="json")
                    status = "SUCCEEDED"
                    error = None
                    retry = False
                with session_factory() as session:
                    repository = InvestigationRepository(session)
                    repository.record_tool_execution(
                        claim.investigation_id,
                        name,
                        arguments,
                        status,
                        attempt=attempt,
                        result=result,
                        error=error,
                    )
                    repository.add_usage(
                        claim.investigation_id, steps=1, tool_calls=1
                    )
                if not retry:
                    break
                attempt += 1
                await anyio.sleep(1)

    with session_factory() as session:
        repository = InvestigationRepository(session)
        investigation = repository.get(claim.investigation_id)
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
            repository.transition(
                investigation.id,
                State.PARTIAL_FAILURE,
                "Investigation tools failed: " + ", ".join(sorted(set(failures))),
            )
            return
        state = investigation.state
        if state is State.EVIDENCE_RETRIEVAL:
            state = repository.transition(investigation.id, State.CORRELATION).state
        if state is State.CORRELATION:
            state = repository.transition(investigation.id, State.RCA_GENERATION).state
        if state is State.RCA_GENERATION:
            repository.transition(investigation.id, State.REPORT_READY)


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
