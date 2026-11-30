from enum import StrEnum


class InvestigationState(StrEnum):
    INITIALIZED = "INITIALIZED"
    PLANNING = "PLANNING"
    EVIDENCE_RETRIEVAL = "EVIDENCE_RETRIEVAL"
    CORRELATION = "CORRELATION"
    RCA_GENERATION = "RCA_GENERATION"
    REPORT_READY = "REPORT_READY"
    RETRYING = "RETRYING"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    FAILED = "FAILED"


S = InvestigationState

_ACTIVE_RESUMABLE = {S.PLANNING, S.EVIDENCE_RETRIEVAL, S.CORRELATION, S.RCA_GENERATION}

ALLOWED_TRANSITIONS: dict[InvestigationState, frozenset[InvestigationState]] = {
    S.INITIALIZED: frozenset({S.PLANNING, S.FAILED}),
    S.PLANNING: frozenset({S.EVIDENCE_RETRIEVAL, S.RETRYING, S.FAILED}),
    S.EVIDENCE_RETRIEVAL: frozenset(
        {S.CORRELATION, S.RETRYING, S.PARTIAL_FAILURE, S.FAILED}
    ),
    S.CORRELATION: frozenset(
        {S.RCA_GENERATION, S.RETRYING, S.PARTIAL_FAILURE, S.FAILED}
    ),
    S.RCA_GENERATION: frozenset(
        {S.REPORT_READY, S.RETRYING, S.PARTIAL_FAILURE, S.FAILED}
    ),
    # RETRYING resumes the stage that is being retried.
    S.RETRYING: frozenset(_ACTIVE_RESUMABLE | {S.PARTIAL_FAILURE, S.FAILED}),
    # A partial failure keeps its evidence and may be retried.
    S.PARTIAL_FAILURE: frozenset({S.RETRYING, S.FAILED}),
    S.REPORT_READY: frozenset(),
    S.FAILED: frozenset(),
}

TERMINAL_STATES = frozenset(s for s, targets in ALLOWED_TRANSITIONS.items() if not targets)


class InvalidTransitionError(Exception):
    def __init__(self, source: InvestigationState, target: InvestigationState) -> None:
        super().__init__(f"Invalid investigation transition: {source} -> {target}")
        self.source = source
        self.target = target


def validate_transition(source: InvestigationState, target: InvestigationState) -> None:
    if target not in ALLOWED_TRANSITIONS[source]:
        raise InvalidTransitionError(source, target)
