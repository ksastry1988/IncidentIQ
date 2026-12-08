import hashlib
import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Header, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.incidents import get_incident_or_raise
from app.dependencies import DbSessionDep
from app.investigations.models import Investigation, InvestigationCreate
from app.investigations.queue import InvestigationQueue
from app.investigations.repository import InvestigationRepository
from app.investigations.state import TERMINAL_STATES, InvestigationState

logger = logging.getLogger(__name__)
incident_router = APIRouter(prefix="/api/v1/incidents", tags=["investigations"])
router = APIRouter(prefix="/api/v1/investigations", tags=["investigations"])

_SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS"}


class InvestigationBudgets(BaseModel):
    max_steps: int = Field(default=20, gt=0)
    max_tool_calls: int = Field(default=50, gt=0)
    max_tokens: int = Field(default=100_000, gt=0)
    max_duration_seconds: int = Field(default=300, gt=0)


class InvestigationCreateResponse(BaseModel):
    investigation_id: UUID
    incident_id: UUID
    status: InvestigationState
    created_at: datetime


class InvestigationResponse(BaseModel):
    investigation_id: UUID
    incident_id: UUID
    status: InvestigationState
    execution_state: dict
    evidence_available: bool
    report_available: bool
    report: dict | None = None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


def _unavailable(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": code, "message": message},
    )


@incident_router.post(
    "/{incident_id}/investigations",
    response_model=InvestigationCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"description": "Duplicate request; existing investigation returned"},
        404: {"description": "Incident not found"},
        503: {"description": "Investigation storage or queue unavailable"},
    },
)
def start_investigation(
    incident_id: UUID,
    session: DbSessionDep,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=255)
    ],
    budgets: InvestigationBudgets = Body(default=InvestigationBudgets()),
) -> InvestigationCreateResponse:
    get_incident_or_raise(session, incident_id)
    # Scope keys per incident; the stored key is a fixed-length digest.
    scoped_key = hashlib.sha256(f"{incident_id}:{idempotency_key}".encode()).hexdigest()
    try:
        investigation, created = InvestigationRepository(session).create(
            InvestigationCreate(
                incident_id=incident_id,
                idempotency_key=scoped_key,
                max_steps=budgets.max_steps,
                max_tool_calls=budgets.max_tool_calls,
                max_tokens=budgets.max_tokens,
                max_duration_seconds=budgets.max_duration_seconds,
            )
        )
    except SQLAlchemyError:
        logger.exception("Investigation creation failed due to a database error")
        raise _unavailable(
            "investigation_persistence_unavailable",
            "The investigation could not be created.",
        ) from None
    if not created:
        response.status_code = status.HTTP_200_OK
    if investigation.state is InvestigationState.INITIALIZED:
        try:
            InvestigationQueue(session).enqueue(investigation.id)
        except SQLAlchemyError:
            logger.exception("Investigation dispatch failed")
            raise _unavailable(
                "investigation_dispatch_unavailable",
                "The investigation could not be dispatched; retry the request.",
            ) from None
    return InvestigationCreateResponse(
        investigation_id=investigation.id,
        incident_id=investigation.incident_id,
        status=investigation.state,
        created_at=investigation.created_at,
    )


def _to_response(
    investigation: Investigation, evidence_available: bool
) -> InvestigationResponse:
    state = investigation.state
    return InvestigationResponse(
        investigation_id=investigation.id,
        incident_id=investigation.incident_id,
        status=state,
        execution_state={
            "state": state,
            "terminal": state in TERMINAL_STATES,
            "step_count": investigation.step_count,
            "tool_call_count": investigation.tool_call_count,
            "tokens_used": investigation.tokens_used,
            "max_steps": investigation.max_steps,
            "max_tool_calls": investigation.max_tool_calls,
            "max_tokens": investigation.max_tokens,
            "max_duration_seconds": investigation.max_duration_seconds,
        },
        evidence_available=evidence_available,
        report_available=state is InvestigationState.REPORT_READY
        or investigation.report is not None,
        report=investigation.report,
        failure_reason=investigation.failure_reason,
        created_at=investigation.created_at,
        updated_at=investigation.updated_at,
        started_at=investigation.started_at,
        completed_at=investigation.completed_at,
    )


@router.get(
    "/{investigation_id}",
    response_model=InvestigationResponse,
    responses={
        404: {"description": "Investigation not found"},
        503: {"description": "Investigation storage unavailable"},
    },
)
def get_investigation(
    investigation_id: UUID, session: DbSessionDep
) -> InvestigationResponse:
    repository = InvestigationRepository(session)
    try:
        investigation = repository.get(investigation_id)
        if investigation is not None:
            evidence_available = any(
                t.status in _SUCCESS_STATUSES
                for t in repository.list_tool_executions(investigation_id)
            )
    except SQLAlchemyError:
        logger.exception("Investigation retrieval failed due to a database error")
        raise _unavailable(
            "investigation_persistence_unavailable",
            "The investigation could not be retrieved.",
        ) from None
    if investigation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "investigation_not_found",
                "message": "Investigation not found.",
            },
        )
    return _to_response(investigation, evidence_available)
