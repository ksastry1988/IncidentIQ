from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class Confidence(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class HypothesisStatus(str, Enum):
    PROPOSED = "PROPOSED"
    SUPPORTED = "SUPPORTED"
    REFUTED = "REFUTED"
    CONFIRMED_ROOT_CAUSE = "CONFIRMED_ROOT_CAUSE"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Hypothesis(_Strict):
    rank: int = Field(ge=1)
    description: str = Field(min_length=1)
    confidence: Confidence
    status: HypothesisStatus = HypothesisStatus.PROPOSED
    supporting_evidence_ids: list[str] = Field(min_length=1)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    verification_evidence_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _confirmed_needs_verification(self) -> "Hypothesis":
        if (
            self.status is HypothesisStatus.CONFIRMED_ROOT_CAUSE
            and not self.verification_evidence_ids
        ):
            raise ValueError(
                "a hypothesis cannot be CONFIRMED_ROOT_CAUSE without "
                "verification_evidence_ids"
            )
        return self


class RCAReport(_Strict):
    summary: str = Field(min_length=1)
    affected_services: list[str] = Field(min_length=1)
    observations: list[str] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(min_length=1)
    contradicting_evidence: list[str]
    missing_evidence: list[str]
    next_steps: list[str] = Field(min_length=1)
    partial_investigation: bool
    unavailable_sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_consistency(self) -> "RCAReport":
        ranks = sorted(h.rank for h in self.hypotheses)
        if ranks != list(range(1, len(ranks) + 1)):
            raise ValueError("hypothesis ranks must be unique and contiguous from 1")
        if self.unavailable_sources and not self.partial_investigation:
            raise ValueError(
                "partial_investigation must be true when unavailable_sources is set"
            )
        return self


class RCAValidationError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def validate_rca_report(payload: Any) -> RCAReport:
    """Validate a raw RCA payload, raising RCAValidationError with readable messages."""
    if not isinstance(payload, dict):
        raise RCAValidationError(["RCA report must be a JSON object"])
    try:
        return RCAReport.model_validate(payload)
    except ValidationError as exc:
        raise RCAValidationError(
            [
                f"{'.'.join(str(p) for p in e['loc']) or 'report'}: {e['msg']}"
                for e in exc.errors()
            ]
        ) from exc
