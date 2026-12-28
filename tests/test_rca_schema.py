import copy

import pytest

from app.rca import RCAValidationError, validate_rca_report

VALID = {
    "summary": "Checkout latency after deploy",
    "affected_services": ["checkout"],
    "observations": ["p99 latency rose at 10:02"],
    "hypotheses": [
        {
            "rank": 1,
            "description": "Bad deploy",
            "confidence": "HIGH",
            "supporting_evidence_ids": ["ev-1"],
        },
        {
            "rank": 2,
            "description": "DB saturation",
            "confidence": "LOW",
            "supporting_evidence_ids": ["ev-2"],
            "contradicting_evidence_ids": ["ev-3"],
        },
    ],
    "contradicting_evidence": ["ev-3"],
    "missing_evidence": ["no trace data"],
    "next_steps": ["Roll back deploy"],
    "partial_investigation": True,
    "unavailable_sources": ["traces"],
}


def _bad(mutate):
    payload = copy.deepcopy(VALID)
    mutate(payload)
    return payload


def test_valid_payload():
    report = validate_rca_report(VALID)
    assert report.hypotheses[0].confidence == "HIGH"


@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda p: p.pop("summary"), "summary"),
        (lambda p: p.pop("next_steps"), "next_steps"),
        (lambda p: p.update(affected_services=[]), "affected_services"),
        (lambda p: p["hypotheses"][0].update(confidence="CERTAIN"), "confidence"),
        (lambda p: p["hypotheses"][0].update(supporting_evidence_ids=[]), "supporting"),
        (lambda p: p["hypotheses"][1].update(rank=1), "ranks"),
        (lambda p: p.update(partial_investigation=False), "partial_investigation"),
        (lambda p: p.update(extra="x"), "extra"),
        (
            lambda p: p["hypotheses"][0].update(status="CONFIRMED_ROOT_CAUSE"),
            "verification_evidence_ids",
        ),
    ],
)
def test_malformed_rejected_with_clear_error(mutate, fragment):
    with pytest.raises(RCAValidationError) as exc:
        validate_rca_report(_bad(mutate))
    assert fragment in str(exc.value)


def test_confirmed_with_verification_ok():
    payload = _bad(
        lambda p: p["hypotheses"][0].update(
            status="CONFIRMED_ROOT_CAUSE", verification_evidence_ids=["ev-9"]
        )
    )
    assert validate_rca_report(payload).hypotheses[0].status == "CONFIRMED_ROOT_CAUSE"


def test_non_object_rejected():
    with pytest.raises(RCAValidationError):
        validate_rca_report("nope")
