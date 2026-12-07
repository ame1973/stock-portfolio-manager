"""Supplied declaration review chains must not manufacture current authority."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from spm_api.dividend_declaration_assessment import (
    DeclarationClaim,
    DeclarationHistoryError,
    DeclarationInput,
    DeclarationReview,
    DeclarationReviewScope,
    DeclarationSourcePin,
    select_reviews,
)
from spm_api.providers.base import EvidenceCitation

OWNER = UUID(int=1)
EVENT = UUID(int=2)
REVISION = UUID(int=3)
SOURCE = UUID(int=4)
START = datetime(2026, 11, 1, tzinfo=UTC)
REASON = "Synthetic explanation for this review."


def scope() -> DeclarationReviewScope:
    return DeclarationReviewScope(
        owner_id=OWNER, event_id=EVENT, revision_id=REVISION, revision_no=7
    )


def claim(kind: str, source_hash: str | None = None) -> DeclarationClaim:
    pin = (
        DeclarationSourcePin(observation_id=SOURCE, source_sha256=source_hash)
        if source_hash is not None
        else None
    )
    return DeclarationClaim.model_validate(
        {
            "kind": kind,
            "citation": EvidenceCitation(
                id=UUID(int=100),
                citation="Synthetic private citation",
                reason=REASON,
                url="https://example.test/document?private=synthetic-secret",
            ),
            "source": pin,
        }
    )


def review(number: int, kind: str | None, *, source_hash: str | None = None) -> DeclarationReview:
    return DeclarationReview(
        id=UUID(int=1000 + number),
        owner_id=OWNER,
        review_no=number,
        previous_id=UUID(int=999 + number) if number > 1 else None,
        request_id=UUID(int=2000 + number),
        audit_id=UUID(int=3000 + number),
        created_at=START + timedelta(seconds=number),
        reason=REASON,
        input=DeclarationInput(
            event_id=EVENT,
            revision_id=REVISION,
            revision_no=7,
            claims=() if kind is None else (claim(kind, source_hash),),
        ),
    )


def test_no_supplied_review_is_not_an_asserted_unknown_or_proof_of_absence() -> None:
    selected = select_reviews(scope(), [])
    assert (selected.head_no, selected.head_id, selected.selected, selected.assessment) == (
        0,
        None,
        None,
        None,
    )
    assert selected.scope == "SUPPLIED_REVIEW_CHAIN_ONLY"
    assert selected.history_completeness == "UNVERIFIED"
    assert selected.authentication_scope == "NOT_ESTABLISHED"
    assert selected.current_use_scope == "NOT_ESTABLISHED"
    assert selected.source_link_scope == "NOT_ESTABLISHED"
    assert selected.document_verification == "NOT_ESTABLISHED"
    assert selected.eligibility_scope == "NOT_ESTABLISHED"
    assert selected.payment_scope == "NOT_ESTABLISHED"


def test_later_review_replaces_selected_claims_without_relabeling_history() -> None:
    first, second, third = review(1, "DECLARED"), review(2, "ESTIMATED"), review(3, None)
    history = (first, second, third)
    latest = select_reviews(scope(), history)
    assert (latest.head_no, latest.head_id, latest.selected) == (3, third.id, third)
    assert latest.assessment is not None and latest.assessment.state == "UNKNOWN"
    original = select_reviews(scope(), history, review_no=1)
    assert original.head_no == 3 and original.selected == first
    assert (
        original.assessment is not None and original.assessment.state == "OWNER_REPORTED_DECLARED"
    )
    middle = select_reviews(scope(), history, review_no=2)
    assert middle.assessment is not None and middle.assessment.state == "OWNER_REPORTED_ESTIMATED"
    missing = select_reviews(scope(), history, review_no=4)
    assert (missing.head_no, missing.selected, missing.assessment) == (3, None, None)
    assert "synthetic-secret" not in repr(latest)
    assert "Synthetic private citation" not in repr(latest)
    with pytest.raises(FrozenInstanceError):
        latest.head_no = 4  # type: ignore[misc]
    with pytest.raises(ValidationError):
        latest.selected.reason = "Changed synthetic reason."  # type: ignore[union-attr,misc]


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": UUID(int=99)},
        {"review_no": 3},
        {"previous_id": None},
        {"previous_id": UUID(int=99)},
        {"id": UUID(int=1001)},
        {"request_id": UUID(int=2001)},
        {"audit_id": UUID(int=3001)},
        {"created_at": START},
        {"reason": "Synthetic\x00private reason"},
    ],
)
def test_invalid_successor_breaks_the_entire_chain_even_for_historical_read(
    changes: dict[str, Any],
) -> None:
    first = review(1, "DECLARED")
    second = review(2, "ESTIMATED").model_copy(update=changes)
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        select_reviews(scope(), [first, second], review_no=1)


@pytest.mark.parametrize("field", ["event_id", "revision_id", "revision_no"])
def test_each_review_must_match_the_supplied_physical_revision(field: str) -> None:
    first = review(1, "DECLARED")
    second = review(2, "ESTIMATED")
    bad = second.input.model_copy(update={field: 8 if field == "revision_no" else UUID(int=99)})
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        select_reviews(scope(), [first, second.model_copy(update={"input": bad})])


def test_source_identity_cannot_change_its_original_hash_between_supplied_reviews() -> None:
    first = review(1, "DECLARED", source_hash="a" * 64)
    same = review(2, "ESTIMATED", source_hash="a" * 64)
    assert select_reviews(scope(), [first, same]).head_no == 2
    changed = review(2, "ESTIMATED", source_hash="b" * 64)
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        select_reviews(scope(), [first, changed])


def test_a_forged_nested_claim_cannot_hide_in_an_unselected_successor() -> None:
    first, second = review(1, "DECLARED"), review(2, "ESTIMATED")
    pin = DeclarationSourcePin.model_construct(observation_id=SOURCE, source_sha256="z" * 64)
    forged = DeclarationClaim.model_construct(
        kind="ESTIMATED", citation=claim("ESTIMATED").citation, source=pin
    )
    invalid = second.input.model_copy(update={"claims": (forged,)})
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        select_reviews(scope(), [first, second.model_copy(update={"input": invalid})], review_no=1)


def test_missing_first_gap_and_reordered_items_never_become_a_valid_chain() -> None:
    first, second, third = review(1, "DECLARED"), review(2, "ESTIMATED"), review(3, None)
    for history in ([second], [first, third], [second, first], [first, second, first]):
        with pytest.raises(
            DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
        ):
            select_reviews(scope(), history)


@pytest.mark.parametrize("number", [0, -1, True, "1", 9223372036854775808])
def test_invalid_requested_sequence_is_not_a_clean_absence(number: Any) -> None:
    with pytest.raises(
        DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
    ):
        select_reviews(scope(), [review(1, "DECLARED")], review_no=number)


def test_invalid_scope_and_unvalidated_inputs_fail_with_fixed_codes() -> None:
    bad_scope = DeclarationReviewScope.model_construct(
        owner_id=OWNER, event_id=EVENT, revision_id=REVISION, revision_no=0
    )
    with pytest.raises(
        DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
    ):
        select_reviews(bad_scope, [])
    with pytest.raises(
        DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
    ):
        select_reviews("synthetic-secret", [])  # type: ignore[arg-type]
    with pytest.raises(
        DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
    ):
        select_reviews(scope(), "synthetic-secret")  # type: ignore[arg-type]
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        select_reviews(scope(), [{"private": "synthetic-secret"}])  # type: ignore[list-item]


def test_review_requires_utc_aware_time_and_valid_initial_predecessor() -> None:
    original = review(1, "DECLARED").model_dump()
    for invalid in (START.replace(tzinfo=None), START.astimezone(timezone(timedelta(hours=8)))):
        with pytest.raises(ValidationError):
            DeclarationReview.model_validate({**original, "created_at": invalid})
    with pytest.raises(ValidationError):
        DeclarationReview.model_validate({**original, "previous_id": UUID(int=9)})
