from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import Base
from app.incidents.models import IncidentCreate
from app.incidents.repository import IncidentRepository
from app.investigations.models import InvestigationCreate
from app.investigations.repository import (
    InvestigationNotFoundError,
    InvestigationRepository,
    ResourceLimitExceeded,
)
from app.investigations.state import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidTransitionError,
    InvestigationState as S,
    validate_transition,
)


@pytest.fixture
def session_factory(tmp_path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{tmp_path / 'investigations.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def incident_id(session_factory):
    with session_factory() as session:
        return IncidentRepository(session).create(
            IncidentCreate(
                idempotency_key="alert-1",
                service="payments",
                title="t",
                description="d",
                severity="critical",
                environment="production",
                detected_at=datetime(2026, 11, 17, tzinfo=timezone.utc),
                initial_symptoms=["x"],
            )
        ).id


def test_every_state_is_covered_and_terminals_have_no_exits():
    assert set(ALLOWED_TRANSITIONS) == set(S)
    assert TERMINAL_STATES == {S.REPORT_READY, S.FAILED}


def test_happy_path_and_retry_paths_are_valid():
    path = [S.INITIALIZED, S.PLANNING, S.EVIDENCE_RETRIEVAL, S.CORRELATION,
            S.RCA_GENERATION, S.REPORT_READY]
    for a, b in zip(path, path[1:]):
        validate_transition(a, b)
    validate_transition(S.RCA_GENERATION, S.RETRYING)
    validate_transition(S.RETRYING, S.RCA_GENERATION)
    validate_transition(S.EVIDENCE_RETRIEVAL, S.PARTIAL_FAILURE)
    validate_transition(S.PARTIAL_FAILURE, S.RETRYING)


@pytest.mark.parametrize(
    "source,target",
    [
        (S.INITIALIZED, S.REPORT_READY),
        (S.PLANNING, S.CORRELATION),
        (S.REPORT_READY, S.PLANNING),
        (S.FAILED, S.RETRYING),
    ],
)
def test_illegal_transitions_are_rejected(source, target):
    with pytest.raises(InvalidTransitionError):
        validate_transition(source, target)


def test_state_counters_and_tool_history_survive_new_session(session_factory, incident_id):
    with session_factory() as session:
        repo = InvestigationRepository(session)
        inv, created = repo.create(
            InvestigationCreate(incident_id=incident_id, idempotency_key="k1")
        )
        assert created and inv.state is S.INITIALIZED
        repo.transition(inv.id, S.PLANNING, "start")
        repo.transition(inv.id, S.EVIDENCE_RETRIEVAL)
        repo.add_usage(inv.id, steps=2, tool_calls=1, tokens=150)
        repo.record_tool_execution(
            inv.id, "get_logs", {"service": "payments"}, "SUCCEEDED",
            result={"entries": []},
        )
        repo.record_tool_execution(
            inv.id, "get_metrics", {}, "FAILED", attempt=3, error="timeout"
        )
        repo.transition(inv.id, S.PARTIAL_FAILURE, "metrics unavailable")

    with session_factory() as session:
        repo = InvestigationRepository(session)
        loaded = repo.get(inv.id)
        assert loaded.state is S.PARTIAL_FAILURE
        assert (loaded.step_count, loaded.tool_call_count, loaded.tokens_used) == (2, 1, 150)
        assert loaded.failure_reason == "metrics unavailable"
        assert loaded.started_at is not None
        assert [(t.from_state, t.to_state) for t in repo.list_transitions(inv.id)] == [
            (S.INITIALIZED, S.PLANNING),
            (S.PLANNING, S.EVIDENCE_RETRIEVAL),
            (S.EVIDENCE_RETRIEVAL, S.PARTIAL_FAILURE),
        ]
        tools = repo.list_tool_executions(inv.id)
        assert [(t.tool_name, t.status, t.attempt) for t in tools] == [
            ("get_logs", "SUCCEEDED", 1),
            ("get_metrics", "FAILED", 3),
        ]
        assert tools[0].result == {"entries": []}


def test_invalid_transition_is_not_persisted(session_factory, incident_id):
    with session_factory() as session:
        repo = InvestigationRepository(session)
        inv, _ = repo.create(InvestigationCreate(incident_id, "k"))
        with pytest.raises(InvalidTransitionError):
            repo.transition(inv.id, S.REPORT_READY)
        assert repo.get(inv.id).state is S.INITIALIZED
        assert repo.list_transitions(inv.id) == []


def test_terminal_transition_sets_completed_at(session_factory, incident_id):
    with session_factory() as session:
        repo = InvestigationRepository(session)
        inv, _ = repo.create(InvestigationCreate(incident_id, "k"))
        failed = repo.transition(inv.id, S.FAILED, "boom")
        assert failed.completed_at is not None and failed.failure_reason == "boom"


def test_duplicate_request_returns_existing_investigation(session_factory, incident_id):
    with session_factory() as session:
        repo = InvestigationRepository(session)
        first, created1 = repo.create(InvestigationCreate(incident_id, "dup"))
        second, created2 = repo.create(InvestigationCreate(incident_id, "dup"))
    assert created1 and not created2
    assert first.id == second.id


def test_unknown_investigation(session_factory):
    with session_factory() as session:
        repo = InvestigationRepository(session)
        assert repo.get(UUID(int=1)) is None
        with pytest.raises(InvestigationNotFoundError):
            repo.transition(UUID(int=1), S.PLANNING)
        with pytest.raises(InvestigationNotFoundError):
            repo.add_usage(UUID(int=1), steps=1)


@pytest.mark.parametrize(
    ("reservation", "limit", "counter"),
    [
        ("reserve_step", "max_steps", "step_count"),
        ("reserve_tool_attempt", "max_tool_calls", "tool_call_count"),
    ],
)
def test_concurrent_budget_reservations_are_atomic(
    session_factory, incident_id, monkeypatch, reservation, limit, counter
):
    with session_factory() as session:
        investigation, _ = InvestigationRepository(session).create(
            InvestigationCreate(incident_id, "race", **{limit: 1})
        )

    barrier = Barrier(2)
    check = InvestigationRepository._check_time_and_tokens

    def synchronized_check(self, record, now):
        remaining = check(self, record, now)
        barrier.wait(timeout=5)
        return remaining

    monkeypatch.setattr(InvestigationRepository, "_check_time_and_tokens", synchronized_check)

    def reserve():
        with session_factory() as session:
            try:
                getattr(InvestigationRepository(session), reservation)(investigation.id)
                return "reserved"
            except ResourceLimitExceeded:
                return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: reserve(), range(2))) == ["rejected", "reserved"]
    with session_factory() as session:
        assert getattr(InvestigationRepository(session).get(investigation.id), counter) == 1


def test_migration_creates_and_drops_investigation_tables(tmp_path):
    from alembic import command
    from alembic.config import Config

    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    config = Config("alembic.ini")
    tables = {
        "investigations",
        "investigation_transitions",
        "tool_executions",
        "investigation_queue",
    }
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        inspector = inspect(connection)
        assert tables <= set(inspector.get_table_names())
        assert "claim_token" in {
            column["name"] for column in inspector.get_columns("investigation_queue")
        }
        assert any(
            c["name"] == "uq_investigations_idempotency_key"
            for c in inspector.get_unique_constraints("investigations")
        )
        command.downgrade(config, "0001_incidents")
        assert not tables & set(inspect(connection).get_table_names())
    engine.dispose()
