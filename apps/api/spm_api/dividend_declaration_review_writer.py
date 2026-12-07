"""Record cited declaration reviews without authenticating or granting financial authority."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Self
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, model_validator
from pydantic_core import PydanticSerializationError
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_declaration_history as history
import spm_api.dividend_event_service as events
import spm_api.dividend_rejection_service as rejections
import spm_api.observation_service as observations
from spm_api.audit import audit, now
from spm_api.db import _abort_uncertain_transaction, savepoint
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_declaration_assessment import DeclarationInput, DeclarationReview
from spm_api.errors import ApiError, Model
from spm_api.providers.base import DividendObservation


class DeclarationWriteError(ValueError):
    """Report fixed codes without disclosing cited input or owner information."""


class ReviewIntent(Model):
    """An explicit replacement snapshot, not authentication or a financial decision."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(repr=False)
    input: DeclarationInput = Field(repr=False)
    expected_review_no: Annotated[int, Field(strict=True, ge=0, le=INT64_MAX)]
    expected_head_id: UUID | None = Field(repr=False)
    confirm_empty: Annotated[bool, Field(strict=True)]
    reason: events.Reason = Field(repr=False)

    @model_validator(mode="after")
    def explicit_selection(self) -> Self:
        if (self.expected_review_no == 0) != (self.expected_head_id is None):
            raise ValueError("The observed review head must be explicit")
        if (not self.input.claims) != self.confirm_empty:
            raise ValueError("An empty cited selection must be explicitly confirmed")
        return self


def _current(con: Connection, owner: UUID, intent: ReviewIntent) -> events.ReviewedEvent:
    event = events.get(con, owner, intent.input.event_id)
    if event is None:
        raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_NOT_FOUND")
    if (
        not isinstance(event, events.ReviewedEvent)
        or event.record.owner_id != owner
        or event.record.event_id != intent.input.event_id
    ):
        raise ValueError("Inconsistent current declaration event")
    if (event.record.revision_id, event.record.revision_no) != (
        intent.input.revision_id,
        intent.input.revision_no,
    ):
        raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_VERSION_CONFLICT")
    if event.record.review_status == "WITHDRAWN":
        raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_WITHDRAWN")
    try:
        rejections.require_clear(
            con,
            owner,
            intent.input.event_id,
            revision_id=intent.input.revision_id,
            version=intent.input.revision_no,
        )
    except rejections.RejectionError as exc:
        if str(exc) == "DIVIDEND_REVISION_REJECTED":
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_REJECTED") from None
        raise
    return event


def _matches(record: DeclarationReview, intent: ReviewIntent, request_id: UUID) -> bool:
    return (
        record.id == intent.id
        and record.input == intent.input
        and record.review_no == intent.expected_review_no + 1
        and record.previous_id == intent.expected_head_id
        and record.request_id == request_id
        and record.reason == intent.reason
    )


def save(
    con: Connection, owner: UUID, intent: ReviewIntent, *, request_id: UUID
) -> DeclarationReview:
    """Append one audited review in a savepoint; the caller must authenticate separately."""
    try:
        return _save(con, owner, intent, request_id=request_id)
    except DeclarationWriteError:
        raise
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        OverflowError,
        ApiError,
        SQLAlchemyError,
        PydanticSerializationError,
    ):
        raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE") from None


@contextmanager
def _guarded_savepoint(con: Connection, raw: sqlite3.Connection, changes: int) -> Iterator[None]:
    """Abort the outer transaction if row changes cross the savepoint boundary."""
    end = changes
    try:
        with savepoint(con):
            if raw.total_changes != changes:
                _abort_uncertain_transaction(con)
                raise ValueError("Declaration savepoint began with unexpected changes")
            try:
                yield
            finally:
                end = raw.total_changes
    except BaseException as error:
        if con.in_transaction() and raw.total_changes != end:
            _abort_uncertain_transaction(con)
            if isinstance(error, Exception):
                raise SQLAlchemyError("DECLARATION_SAVEPOINT_OUTCOME_UNCERTAIN") from None
        raise
    if raw.total_changes != end:
        # The savepoint has been released; only the outer rollback can undo late writes.
        _abort_uncertain_transaction(con)
        raise ValueError("Declaration savepoint ended with unexpected changes")


def _save(
    con: Connection, owner: UUID, intent: ReviewIntent, *, request_id: UUID
) -> DeclarationReview:
    if not con.in_transaction() or con.get_execution_options().get("writer") is not True:
        raise DeclarationWriteError("WRITE_UNIT_OF_WORK_REQUIRED")
    try:
        if not isinstance(owner, UUID) or not isinstance(intent, ReviewIntent):
            raise ValueError
        if not isinstance(request_id, UUID):
            raise ValueError
        checked = ReviewIntent.model_validate(intent.model_dump(warnings="error"))
        if checked != intent:
            raise ValueError
        intent = checked
    except (ValueError, TypeError, OverflowError, PydanticSerializationError):
        raise DeclarationWriteError("INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE") from None
    if intent.expected_review_no == INT64_MAX:
        raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_VERSION_EXHAUSTED")
    raw = con.connection.driver_connection
    if type(raw) is not sqlite3.Connection:
        raise ValueError("Unsupported declaration review connection")
    changes = raw.total_changes
    with _guarded_savepoint(con, raw, changes):
        active = con.execute(
            text("SELECT 1 FROM owners WHERE id=:id AND is_active=1"), {"id": str(owner)}
        ).first()
        if raw.total_changes != changes:
            raise ValueError("Owner scope changed during the read")
        if active is None:
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_OWNER_UNAVAILABLE")
        retained = history.read(
            con,
            owner,
            intent.input.event_id,
            intent.input.revision_id,
            intent.input.revision_no,
        )
        if retained is None:
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_NOT_FOUND")
        target_no = intent.expected_review_no + 1
        target = retained.selected if target_no == retained.head_no else None
        if target_no < retained.head_no:
            earlier = history.read(
                con,
                owner,
                intent.input.event_id,
                intent.input.revision_id,
                intent.input.revision_no,
                review_no=target_no,
            )
            if earlier is None or (earlier.head_no, earlier.head_id) != (
                retained.head_no,
                retained.head_id,
            ):
                raise ValueError("Inconsistent historical declaration head")
            target = earlier.selected
        if target is not None and target.id == intent.id:
            if not _matches(target, intent, request_id):
                raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_CONFLICT")
            if raw.total_changes != changes:
                raise ValueError("Declaration replay changed during its read")
            return target
        if con.execute(
            text("SELECT 1 FROM dividend_declaration_reviews WHERE id=:id"),
            {"id": str(intent.id)},
        ).first():
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_CONFLICT")
        if con.execute(
            text(
                "SELECT 1 FROM dividend_declaration_reviews "
                "WHERE owner_id=:owner AND request_id=:id"
            ),
            {"owner": str(owner), "id": str(request_id)},
        ).first():
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_CONFLICT")
        if con.execute(
            text(
                "SELECT 1 FROM audit_events WHERE entity_type='dividend_declaration_review' "
                "AND entity_id=:id"
            ),
            {"id": str(intent.id)},
        ).first():
            raise ValueError("Orphan declaration review audit")
        if (retained.head_no, retained.head_id) != (
            intent.expected_review_no,
            intent.expected_head_id,
        ):
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_VERSION_CONFLICT")
        previous = retained.selected
        if (previous is None) != (retained.head_no == 0):
            raise ValueError("Inconsistent declaration review head")
        event = _current(con, owner, intent)
        source_audits = con.execute(
            text("""
            SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision'
              AND entity_id=:id AND action='DIVIDEND_EVENT_REVISED'
        """),
            {"id": str(intent.input.revision_id)},
        ).all()
        if len(source_audits) != 1:
            raise ValueError("Missing event revision audit")
        at = now()
        if not isinstance(at, datetime) or at.utcoffset() is None:
            raise ValueError("Invalid declaration review time")
        at = at.astimezone(UTC)
        if (
            at < event.record.created_at
            or at < events._time(source_audits[0].created_at)
            or (previous is not None and at < previous.created_at)
        ):
            raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_TIME_CONFLICT")
        seen: set[UUID] = set()
        for claim in intent.input.claims:
            pin = claim.source
            if pin is None or pin.observation_id in seen:
                continue
            source = observations.owned_original_dividend(con, owner, pin.observation_id)
            if (
                not isinstance(source, DividendObservation)
                or source.security_id != event.record.terms.security_id
                or source.normalized_sha256 != pin.source_sha256
            ):
                raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_SOURCE_CHANGED")
            retrieved_at, first_seen_at = history._source_times(con, owner, pin.observation_id)
            if retrieved_at > at or first_seen_at > at:
                raise DeclarationWriteError("DIVIDEND_DECLARATION_REVIEW_TIME_CONFLICT")
            seen.add(pin.observation_id)
        if raw.total_changes != changes:
            raise ValueError("Declaration scope changed before the write")
        # The audit assigns its own ID; the fingerprint does not include audit_id.
        record = DeclarationReview(
            id=intent.id,
            owner_id=owner,
            review_no=target_no,
            previous_id=intent.expected_head_id,
            request_id=request_id,
            audit_id=uuid4(),
            created_at=at,
            reason=intent.reason,
            input=intent.input,
        )
        audit(
            con,
            str(owner),
            "dividend_declaration_review",
            str(intent.id),
            "DIVIDEND_DECLARATION_REVIEW_RECORDED",
            request_id=str(request_id),
            before=history._payload(previous) if previous else None,
            after=history._payload(record),
            reason=intent.reason,
            at=at,
        )
        if raw.total_changes != changes + 1:
            raise ValueError("Unexpected declaration audit write")
        entries = con.execute(
            text(
                "SELECT id FROM audit_events WHERE entity_type='dividend_declaration_review' "
                "AND entity_id=:id"
            ),
            {"id": str(intent.id)},
        ).all()
        if len(entries) != 1:
            raise ValueError("Missing declaration audit")
        record = record.model_copy(update={"audit_id": events._uuid(entries[0].id)})
        values: dict[str, Any] = history._storage(record)
        columns = ",".join(values)
        parameters = ",".join(":" + key for key in values)
        inserted = con.execute(
            text(f"INSERT INTO dividend_declaration_reviews({columns}) VALUES ({parameters})"),
            values,
        )
        if inserted.rowcount != 1 or raw.total_changes != changes + 2:
            raise ValueError("Unexpected declaration review write")
        result = history.read(
            con,
            owner,
            intent.input.event_id,
            intent.input.revision_id,
            intent.input.revision_no,
        )
        if (
            result is None
            or result.head_no != target_no
            or result.head_id != intent.id
            or result.selected != record
            or result.selected is None
            or not _matches(result.selected, intent, request_id)
        ):
            raise ValueError("Inconsistent stored declaration review")
        _current(con, owner, intent)
        if (
            con.execute(
                text("SELECT 1 FROM owners WHERE id=:id AND is_active=1"), {"id": str(owner)}
            ).first()
            is None
        ):
            raise ValueError("Declaration owner changed before return")
        if raw.total_changes != changes + 2:
            raise ValueError("Declaration scope changed after the write")
        return result.selected
