"""Protected reads of recorded declaration reviews, without financial authority."""

import sqlite3
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic_core import PydanticSerializationError
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_declaration_assessment as comparison
import spm_api.dividend_declaration_history as history
import spm_api.dividend_event_service as events
from spm_api.db import unit_of_work
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_declaration_history_models import (
    RecordedDeclarationReview,
    RecordedDeclarationSelection,
)
from spm_api.dividend_declaration_preview_routes import _public_assessment
from spm_api.errors import ApiError, Error
from spm_api.security import COOKIE, AuthDep, read_auth

router = APIRouter(
    prefix="/{event_id}",
    tags=["Recorded dividend declaration reviews"],
    responses={code: {"model": Error} for code in (401, 403, 404, 422, 503)},
)
HistoryVersion = Annotated[int, Query(ge=1, le=2_147_483_647)]


def _unchanged(raw: sqlite3.Connection, changes: int) -> None:
    if raw.total_changes != changes:
        raise ValueError("Declaration review changed during the read")


@router.get("/declaration-reviews", operation_id="get_recorded_dividend_declaration_review")
def recorded_review(
    event_id: UUID,
    request: Request,
    auth: AuthDep,
    revision_id: UUID,
    revision_no: HistoryVersion,
    review_no: Annotated[str | None, Query(max_length=19, pattern=r"^[1-9][0-9]{0,18}$")] = None,
) -> RecordedDeclarationSelection:
    """Select one retained snapshot after validating all retained successors."""
    number = int(review_no) if review_no is not None else None
    if number is not None and number > INT64_MAX:
        raise ApiError(422, "INVALID_DECLARATION_REVIEW_NUMBER", "The review number is invalid")
    try:
        with unit_of_work(request.app.state.engine) as con:
            raw = con.connection.driver_connection
            if type(raw) is not sqlite3.Connection:
                raise ValueError("Unsupported declaration history connection")
            changes = raw.total_changes
            initial = read_auth(con, request.cookies.get(COOKIE))
            if (initial.owner.id, initial.session_id) != (auth.owner.id, auth.session_id):
                raise ApiError(401, "UNAUTHORIZED", "Sign in to continue")
            result = history.read(
                con, initial.owner.id, event_id, revision_id, revision_no, review_no=number
            )
            _unchanged(raw, changes)
            if result is None:
                raise ApiError(404, "NOT_FOUND", "Dividend event revision not found")
            expected_scope = comparison.DeclarationReviewScope(
                owner_id=initial.owner.id,
                event_id=event_id,
                revision_id=revision_id,
                revision_no=revision_no,
            )
            if (
                not isinstance(result, comparison.DeclarationReviewSelection)
                or result.review_scope != expected_scope
                or type(result.head_no) is not int
                or not 0 <= result.head_no <= INT64_MAX
                or (result.head_no == 0) != (result.head_id is None)
                or (result.head_id is not None and not isinstance(result.head_id, UUID))
                or result.scope != "SUPPLIED_REVIEW_CHAIN_ONLY"
                or result.history_completeness != "UNVERIFIED"
                or result.authentication_scope != "NOT_ESTABLISHED"
                or result.current_use_scope != "NOT_ESTABLISHED"
                or result.source_link_scope != "NOT_ESTABLISHED"
                or result.document_verification != "NOT_ESTABLISHED"
                or result.eligibility_scope != "NOT_ESTABLISHED"
                or result.payment_scope != "NOT_ESTABLISHED"
            ):
                raise ValueError("Inconsistent retained declaration selection")
            event = events.get(con, initial.owner.id, event_id, version=revision_no)
            if (
                not isinstance(event, events.ReviewedEvent)
                or (event.record.owner_id, event.record.event_id, event.record.revision_id)
                != (initial.owner.id, event_id, revision_id)
                or event.record.revision_no != revision_no
            ):
                raise ValueError("Inconsistent retained event revision")
            selected = result.selected
            public = None
            if selected is None:
                if result.assessment is not None or (
                    result.head_no > 0 and (number is None or number <= result.head_no)
                ):
                    raise ValueError("Inconsistent absent declaration selection")
            else:
                if (
                    not isinstance(selected, comparison.DeclarationReview)
                    or selected.owner_id != initial.owner.id
                    or (
                        selected.input.event_id,
                        selected.input.revision_id,
                        selected.input.revision_no,
                    )
                    != (event_id, revision_id, revision_no)
                    or (number is not None and selected.review_no != number)
                    or (number is None and selected.review_no != result.head_no)
                    or not isinstance(result.assessment, comparison.DeclarationAssessment)
                    or result.assessment != comparison.assess(selected.input)
                ):
                    raise ValueError("Inconsistent selected declaration review")
                public = RecordedDeclarationReview(
                    id=selected.id,
                    review_no=str(selected.review_no),
                    previous_id=selected.previous_id,
                    reason=selected.reason,
                    created_at=selected.created_at,
                    assessment=_public_assessment(
                        result.assessment, security_id=event.record.terms.security_id
                    ),
                )
            answer = RecordedDeclarationSelection(
                event_id=event_id,
                revision_id=revision_id,
                revision_no=revision_no,
                security_id=event.record.terms.security_id,
                head_no=str(result.head_no),
                head_id=result.head_id,
                selected=public,
                scope="OWNER_RECORDED_DECLARATION_REVIEWS_ONLY",
                history_completeness=result.history_completeness,
                historical_authentication_scope=result.authentication_scope,
                current_use_scope=result.current_use_scope,
                source_link_scope=result.source_link_scope,
                document_verification=result.document_verification,
                eligibility_scope=result.eligibility_scope,
                payment_scope=result.payment_scope,
            )
            _unchanged(raw, changes)
            final = read_auth(con, request.cookies.get(COOKIE))
            if (final.owner.id, final.session_id) != (initial.owner.id, initial.session_id):
                raise ApiError(401, "UNAUTHORIZED", "Sign in to continue")
            _unchanged(raw, changes)
            return answer
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        SQLAlchemyError,
        PydanticSerializationError,
    ):
        raise ApiError(
            503,
            "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE",
            "The declaration history cannot be read safely",
        ) from None
