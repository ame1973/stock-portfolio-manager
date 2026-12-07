"""Explicit declaration claims are review inputs, not verified dividends."""

from dataclasses import FrozenInstanceError
from uuid import UUID

import pytest
from pydantic import ValidationError

from spm_api.dividend_declaration_assessment import (
    DeclarationClaim,
    DeclarationInput,
    DeclarationSourcePin,
    assess,
)
from spm_api.providers.base import EvidenceCitation

EVENT = UUID("11111111-1111-4111-8111-111111111111")
REVISION = UUID("22222222-2222-4222-8222-222222222222")
SOURCE = UUID("33333333-3333-4333-8333-333333333333")


def claim(
    kind: str, number: int = 1, source: DeclarationSourcePin | None = None
) -> DeclarationClaim:
    return DeclarationClaim.model_validate(
        {
            "kind": kind,
            "citation": EvidenceCitation(
                id=UUID(int=number),
                citation="Synthetic document reference",
                url="https://example.test/document?private=synthetic-secret",
                reason="Synthetic explicit description of the cited terms.",
            ),
            "source": source,
        }
    )


def proposal(*claims: DeclarationClaim) -> DeclarationInput:
    return DeclarationInput(event_id=EVENT, revision_id=REVISION, revision_no=3, claims=claims)


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ((), "UNKNOWN"),
        (("UNKNOWN",), "UNKNOWN"),
        (("DECLARED",), "OWNER_REPORTED_DECLARED"),
        (("ESTIMATED",), "OWNER_REPORTED_ESTIMATED"),
        (("DECLARED", "DECLARED"), "OWNER_REPORTED_DECLARED"),
        (("DECLARED", "UNKNOWN"), "UNKNOWN"),
        (("ESTIMATED", "UNKNOWN"), "UNKNOWN"),
        (("DECLARED", "ESTIMATED"), "CONFLICT"),
        (("DECLARED", "UNKNOWN", "ESTIMATED"), "CONFLICT"),
    ],
)
def test_only_explicit_cited_claims_determine_review_state(
    kinds: tuple[str, ...], expected: str
) -> None:
    value = proposal(*(claim(kind, index + 1) for index, kind in enumerate(kinds)))
    result = assess(value)
    assert (result.event_id, result.revision_id, result.revision_no) == (EVENT, REVISION, 3)
    assert result.state == expected
    assert result.claims == value.claims
    assert result.scope == "CITED_INPUT_ONLY"
    assert result.history_completeness == "UNVERIFIED"
    assert result.source_link_scope == "NOT_ESTABLISHED"
    assert result.document_verification == "NOT_ESTABLISHED"
    assert result.eligibility_scope == "NOT_ESTABLISHED"
    assert result.payment_scope == "NOT_ESTABLISHED"


def test_selected_claims_are_frozen_ordered_and_do_not_leak_in_repr() -> None:
    first = claim("DECLARED", 1)
    second = claim("ESTIMATED", 2)
    value = proposal(second, first)
    result = assess(value)
    assert result.claims == (first, second)
    assert result == assess(proposal(first, second))
    assert "synthetic-secret" not in repr(result)
    assert "Synthetic document reference" not in repr(value)
    with pytest.raises(FrozenInstanceError):
        result.state = "UNKNOWN"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        result.claims[0].citation.citation = "Changed"  # type: ignore[misc]


def test_duplicate_claim_id_and_conflicting_source_pins_are_rejected() -> None:
    with pytest.raises(ValidationError):
        proposal(claim("DECLARED"), claim("ESTIMATED"))
    first_pin = DeclarationSourcePin(observation_id=SOURCE, source_sha256="a" * 64)
    same_pin = DeclarationSourcePin(observation_id=SOURCE, source_sha256="a" * 64)
    changed_pin = DeclarationSourcePin(observation_id=SOURCE, source_sha256="b" * 64)
    assert (
        assess(proposal(claim("DECLARED", 1, first_pin), claim("ESTIMATED", 2, same_pin))).state
        == "CONFLICT"
    )
    with pytest.raises(ValidationError):
        proposal(claim("DECLARED", 1, first_pin), claim("ESTIMATED", 2, changed_pin))


def test_explicit_source_pins_and_bounded_claim_count() -> None:
    with pytest.raises(ValidationError):
        DeclarationSourcePin(observation_id=SOURCE, source_sha256="A" * 64)
    with pytest.raises(ValidationError):
        DeclarationSourcePin(observation_id=SOURCE, source_sha256="a" * 63)
    assert len(assess(proposal(*(claim("DECLARED", i + 1) for i in range(100)))).claims) == 100
    with pytest.raises(ValidationError):
        proposal(*(claim("DECLARED", i + 1) for i in range(101)))


def test_no_inference_from_adjustment_basis_workflow_dates_or_missing_kind() -> None:
    value = proposal().model_dump()
    for extra in ("adjustment_basis", "workflow_status", "pay_date", "announce_date"):
        with pytest.raises(ValidationError):
            DeclarationInput.model_validate({**value, extra: "synthetic"})
    with pytest.raises(ValidationError):
        DeclarationClaim.model_validate({"citation": claim("DECLARED").citation})
    with pytest.raises(ValidationError):
        DeclarationClaim.model_validate(
            {"kind": "AS_DECLARED", "citation": claim("DECLARED").citation}
        )
    cited = claim("DECLARED").citation.model_dump()
    with pytest.raises(ValidationError):
        DeclarationClaim.model_validate(
            {"kind": "DECLARED", "citation": {**cited, "reason": "Synthetic\x00private input"}}
        )


def test_assessment_copies_and_freezes_selected_source_pin() -> None:
    pin = DeclarationSourcePin(observation_id=SOURCE, source_sha256="a" * 64)
    value = proposal(claim("DECLARED", 1, pin))
    result = assess(value)
    assert result.claims[0] is not value.claims[0]
    result_source = result.claims[0].source
    assert result_source is not None and result_source == pin and result_source is not pin
    with pytest.raises(ValidationError):
        result_source.source_sha256 = "b" * 64  # type: ignore[misc]


def test_assess_revalidates_forged_inputs_without_leaking_content() -> None:
    invalid = DeclarationInput.model_construct(
        event_id=EVENT, revision_id=REVISION, revision_no=0, claims=(claim("DECLARED"),)
    )
    with pytest.raises(ValueError, match="^INVALID_DIVIDEND_DECLARATION_INPUT$"):
        assess(invalid)
    bad_pin = DeclarationSourcePin.model_construct(observation_id=SOURCE, source_sha256="z" * 64)
    bad_claim = DeclarationClaim.model_construct(
        kind="DECLARED", citation=claim("DECLARED").citation, source=bad_pin
    )
    bad_nested = DeclarationInput.model_construct(
        event_id=EVENT, revision_id=REVISION, revision_no=3, claims=(bad_claim,)
    )
    with pytest.raises(ValueError, match="^INVALID_DIVIDEND_DECLARATION_INPUT$"):
        assess(bad_nested)
    with pytest.raises(ValueError, match="^INVALID_DIVIDEND_DECLARATION_INPUT$"):
        assess({"private": "synthetic-secret"})  # type: ignore[arg-type]
