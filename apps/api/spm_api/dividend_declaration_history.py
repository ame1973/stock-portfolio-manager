"""Read retained declaration reviews without granting current or financial authority."""

import json
import sqlite3
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic_core import PydanticSerializationError
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_eligibility_service as eligibility
import spm_api.dividend_event_service as events
import spm_api.dividend_rejection_service as rejections
import spm_api.observation_service as observations
from spm_api.audit import canonical, digest, stamp
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_declaration_assessment import (
    DeclarationHistoryError,
    DeclarationInput,
    DeclarationReview,
    DeclarationReviewScope,
    DeclarationReviewSelection,
    assess,
    select_reviews,
)
from spm_api.errors import ApiError
from spm_api.providers.base import DividendObservation

_AUDIT_FIELDS = (
    "id",
    "owner_id",
    "event_id",
    "revision_id",
    "revision_no",
    "review_no",
    "previous_id",
    "request_id",
    "input_sha256",
    "created_at",
)


def _storage(record: DeclarationReview) -> dict[str, Any]:
    wire = canonical(record.input.model_dump(mode="json", warnings="error"))
    return {
        "id": str(record.id),
        "owner_id": str(record.owner_id),
        "event_id": str(record.input.event_id),
        "revision_id": str(record.input.revision_id),
        "revision_no": record.input.revision_no,
        "review_no": record.review_no,
        "previous_id": str(record.previous_id) if record.previous_id is not None else None,
        "request_id": str(record.request_id),
        "audit_id": str(record.audit_id),
        "input_json": wire,
        "input_sha256": digest(wire),
        "reason": record.reason,
        "created_at": stamp(record.created_at),
    }


def _payload(record: DeclarationReview) -> dict[str, Any]:
    values = _storage(record)
    return {
        **{name: values[name] for name in _AUDIT_FIELDS},
        "reason_sha256": digest(canonical(record.reason)),
        "scope": "OWNER_DECLARATION_REVIEW_ONLY",
    }


def read(
    con: Connection,
    owner: UUID,
    event_id: UUID,
    revision_id: UUID,
    revision_no: int,
    *,
    review_no: int | None = None,
) -> DeclarationReviewSelection | None:
    """Verify supplied scope and retained chains in one SQLite snapshot, without authentication."""
    if (
        not con.in_transaction()
        or not all(isinstance(value, UUID) for value in (owner, event_id, revision_id))
        or type(revision_no) is not int
        or not 1 <= revision_no <= 2_147_483_647
        or (
            review_no is not None
            and (type(review_no) is not int or not 1 <= review_no <= INT64_MAX)
        )
    ):
        raise DeclarationHistoryError("INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE")
    try:
        raw = con.connection.driver_connection
        if type(raw) is not sqlite3.Connection:
            raise ValueError("Unsupported declaration history connection")
        changes = raw.total_changes

        def checked(
            value: DeclarationReviewSelection | None,
        ) -> DeclarationReviewSelection | None:
            if raw.total_changes != changes:
                raise ValueError("Declaration history changed during the read")
            return value

        current = events.get(con, owner, event_id)
        if current is None:
            return checked(None)
        event = (
            current
            if current.record.revision_no == revision_no
            else events.get(con, owner, event_id, version=revision_no)
        )
        if event is None or event.record.revision_id != revision_id:
            return checked(None)
        if rejections.history(con, owner, event_id) is None:
            raise ValueError("Missing rejection history")
        event_audits = con.execute(
            text("""
            SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision'
              AND entity_id=:id AND action='DIVIDEND_EVENT_REVISED'
        """),
            {"id": str(revision_id)},
        ).all()
        if len(event_audits) != 1:
            raise ValueError("Missing event revision audit")
        event_audit_time = events._time(event_audits[0].created_at)
        rows = (
            con.execute(
                text("""
                SELECT review.* FROM dividend_declaration_reviews review
                WHERE review.revision_id=:revision OR
                      (review.event_id=:event AND review.revision_no=:number)
                ORDER BY review.review_no,review.id
            """),
                {"event": str(event_id), "revision": str(revision_id), "number": revision_no},
            )
            .mappings()
            .all()
        )
        records: list[DeclarationReview] = []
        sources: dict[UUID, tuple[DividendObservation, datetime, datetime]] = {}
        # ponytail: scan all supplied reviews and audits; batch verified history if it grows.
        for row in rows:
            wire = row["input_json"]
            if not isinstance(wire, str) or len(wire.encode("utf-8")) > 2_097_152:
                raise ValueError("Invalid declaration input")
            original = DeclarationInput.model_validate(json.loads(wire))
            record = DeclarationReview.model_validate(
                {
                    "id": events._uuid(row["id"]),
                    "owner_id": events._uuid(row["owner_id"]),
                    "review_no": row["review_no"],
                    "previous_id": (
                        events._uuid(row["previous_id"]) if row["previous_id"] is not None else None
                    ),
                    "request_id": events._uuid(row["request_id"]),
                    "audit_id": events._uuid(row["audit_id"]),
                    "created_at": events._time(row["created_at"]),
                    "reason": row["reason"],
                    "input": original,
                }
            )
            values = _storage(record)
            if (
                any(row[key] != value for key, value in values.items())
                or record.owner_id != owner
                or record.input.event_id != event_id
                or record.input.revision_id != revision_id
                or record.input.revision_no != revision_no
                or record.created_at < event.record.created_at
                or record.created_at < event_audit_time
            ):
                raise ValueError("Inconsistent declaration review scope")
            for claim in record.input.claims:
                if claim.source is None:
                    continue
                pin = claim.source
                if pin.observation_id not in sources:
                    source = observations.owned_original_dividend(con, owner, pin.observation_id)
                    if not isinstance(source, DividendObservation):
                        raise ValueError("Missing original declaration source")
                    sightings = con.execute(
                        text("""
                        SELECT observation.retrieved_at,run.finished_at
                        FROM dividend_observations observation
                        JOIN provider_observation_sightings sight
                          ON sight.dividend_observation_id=observation.id
                        JOIN provider_runs run ON run.id=sight.run_id
                        WHERE observation.id=:id AND observation.provenance_version=1
                          AND run.owner_id=:owner AND run.provenance_version=1
                          AND run.operation='DIVIDENDS' AND run.status='OK_WITH_DATA'
                          AND run.security_id=observation.security_id
                          AND run.provider_id=observation.provider_id
                          AND run.origin_group=observation.origin_group
                    """),
                        {"id": str(pin.observation_id), "owner": str(owner)},
                    ).all()
                    if not sightings:
                        raise ValueError("Missing owner source sighting")
                    retrieved_at = eligibility._timestamp(sightings[0].retrieved_at)
                    first_seen_at = min(
                        eligibility._timestamp(item.finished_at) for item in sightings
                    )
                    sources[pin.observation_id] = (source, retrieved_at, first_seen_at)
                source, retrieved_at, first_seen_at = sources[pin.observation_id]
                if (
                    source.security_id != event.record.terms.security_id
                    or source.normalized_sha256 != pin.source_sha256
                    or retrieved_at > record.created_at
                    or first_seen_at > record.created_at
                ):
                    raise ValueError("Inconsistent original declaration source")
            audits = (
                con.execute(
                    text("""
                    SELECT * FROM audit_events
                    WHERE entity_type='dividend_declaration_review' AND entity_id=:id
                """),
                    {"id": str(record.id)},
                )
                .mappings()
                .all()
            )
            previous = records[-1] if records else None
            if len(audits) != 1:
                raise ValueError("Missing or duplicate declaration audit")
            entry = audits[0]
            if (
                entry["id"] != str(record.audit_id)
                or entry["owner_id"] != str(owner)
                or entry["action"] != "DIVIDEND_DECLARATION_REVIEW_RECORDED"
                or entry["request_id"] != str(record.request_id)
                or entry["reason"] != record.reason
                or entry["created_at"] != stamp(record.created_at)
                or entry["before_sha256"]
                != (digest(canonical(_payload(previous))) if previous else None)
                or entry["after_sha256"] != digest(canonical(_payload(record)))
            ):
                raise ValueError("Inconsistent declaration audit")
            records.append(record)
        selected_scope = DeclarationReviewScope(
            owner_id=owner, event_id=event_id, revision_id=revision_id, revision_no=revision_no
        )
        result = select_reviews(selected_scope, records, review_no=review_no)
        head = records[-1] if records else None
        chosen = (
            head
            if review_no is None
            else records[review_no - 1]
            if review_no <= len(records)
            else None
        )
        if (
            not isinstance(result, DeclarationReviewSelection)
            or result.review_scope != selected_scope
            or result.head_no != (head.review_no if head else 0)
            or result.head_id != (head.id if head else None)
            or result.selected != chosen
            or result.assessment != (assess(chosen.input) if chosen else None)
            or result.scope != "SUPPLIED_REVIEW_CHAIN_ONLY"
            or result.history_completeness != "UNVERIFIED"
            or result.authentication_scope != "NOT_ESTABLISHED"
            or result.current_use_scope != "NOT_ESTABLISHED"
            or result.source_link_scope != "NOT_ESTABLISHED"
            or result.document_verification != "NOT_ESTABLISHED"
            or result.eligibility_scope != "NOT_ESTABLISHED"
            or result.payment_scope != "NOT_ESTABLISHED"
        ):
            raise ValueError("Inconsistent declaration selection")
        return checked(result)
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
        raise DeclarationHistoryError("DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE") from None
