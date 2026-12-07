"""Protected event decisions without granting present economic use."""

import sqlite3
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response
from pydantic_core import PydanticSerializationError
from sqlalchemy import Connection, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_candidate_service as candidates
import spm_api.dividend_event_models as models
import spm_api.dividend_event_service as events
import spm_api.dividend_event_writer as writer
import spm_api.dividend_rejection_service as rejections
import spm_api.dividend_rejection_writer as rejection_writer
from spm_api.audit import audit, canonical, digest, now
from spm_api.candidate_models import CandidateAssessment, CandidateEvidenceCheck
from spm_api.db import unit_of_work
from spm_api.decimal_types import IsoDate
from spm_api.dividend_declaration_history_routes import router as declaration_history_router
from spm_api.dividend_evidence import DividendTerms, EvidenceAssessment
from spm_api.errors import ApiError, Error, Model
from spm_api.master_service import security_row
from spm_api.mutations import check_version, mutate
from spm_api.pagination import Page, PageDep, paginate, validate_date_page, validate_version_page
from spm_api.security import Auth, AuthDep, DividendEventVersionDep, WriteDep

router = APIRouter(
    prefix="/api/v1/dividends/events",
    tags=["Dividend event decisions"],
    responses={code: {"model": Error} for code in (401, 403, 404, 422, 503)},
)
router.include_router(declaration_history_router)
verification_router = APIRouter(
    prefix="/api/v1/dividends",
    tags=["Dividend event decisions"],
    responses={code: {"model": Error} for code in (401, 403, 404, 422, 503)},
)


def _unavailable() -> ApiError:
    return ApiError(503, "DIVIDEND_EVENT_HISTORY_UNAVAILABLE", "The event cannot be read safely")


def _write_failure(error: events.EventError) -> ApiError:
    code = str(error)
    if code in {"DIVIDEND_EVENT_NOT_FOUND", "DIVIDEND_EVENT_SECURITY_UNAVAILABLE"}:
        return ApiError(404, "NOT_FOUND", "Dividend event or security not found")
    if code == "DIVIDEND_EVENT_OWNER_UNAVAILABLE":
        return ApiError(401, "UNAUTHORIZED", "Authentication is required")
    if code == "CANDIDATE_NOT_FOUND":
        return ApiError(404, "NOT_FOUND", "Dividend candidate not found")
    if code == "CANDIDATE_OWNER_UNAVAILABLE":
        return ApiError(401, "UNAUTHORIZED", "Authentication is required")
    if code == "CANDIDATE_VERSION_CONFLICT":
        return ApiError(412, "PRECONDITION_FAILED", "The observed candidate changed; reload it")
    if code in {
        "CANDIDATE_DISMISSED",
        "CANDIDATE_BASIS_CHANGED",
        "CANDIDATE_SOURCE_CHANGED",
        "DIVIDEND_EVENT_CANDIDATE_ALREADY_USED",
        "DIVIDEND_EVENT_LOCKED",
    }:
        return ApiError(409, code, "The candidate cannot be adopted into this event")
    if code == "DIVIDEND_EVENT_WITHDRAWN":
        return ApiError(409, code, "The event is already withdrawn")
    if code in {"INVALID_DIVIDEND_EVENT_SCOPE", "INVALID_DIVIDEND_EVENT_DECISION"}:
        return ApiError(422, code, "The dividend event decision is invalid")
    if code == "DIVIDEND_EVENT_VERSION_CONFLICT":
        return ApiError(412, "PRECONDITION_FAILED", "The observed event changed; reload it")
    if code == "DIVIDEND_REJECTION_VERSION_CONFLICT":
        return ApiError(412, "PRECONDITION_FAILED", "The observed rejection changed; reload it")
    if code == "DIVIDEND_REJECTION_CONFIRMATION_REQUIRED":
        return ApiError(409, code, "The current rejection requires explicit resolution")
    if code in {
        "DIVIDEND_EVENT_PROJECTION_REQUIRED",
        "DIVIDEND_EVENT_SECURITY_CHANGED",
        "DIVIDEND_EVENT_REVISION_CONFLICT",
        "DIVIDEND_EVENT_TIME_CONFLICT",
        "DIVIDEND_EVENT_VERSION_EXHAUSTED",
    }:
        return ApiError(409, code, "The dividend event decision cannot be accepted")
    return _unavailable()


def _owned(
    con: Connection, owner: UUID, event_id: UUID, *, version: int | None = None
) -> events.ReviewedEvent:
    result = events.get(con, owner, event_id, version=version)
    if result is None:
        raise ApiError(404, "NOT_FOUND", "Dividend event not found")
    return result


def _assessment(value: EvidenceAssessment | None) -> CandidateAssessment | None:
    if value is None:
        return None
    return CandidateAssessment(
        status=value.status,
        independent_origins=tuple(sorted(value.independent_origins)),
        eligible_observation_ids=value.eligible_observation_ids,
        conflicting_fields=tuple(sorted(value.conflicting_fields)),
        incomplete_reasons=tuple(sorted(value.incomplete_reasons)),
        checks=tuple(
            CandidateEvidenceCheck(
                observation_id=check.observation_id,
                supporting_fields=tuple(sorted(check.supporting_fields)),
                conflicting_fields=tuple(sorted(check.conflicting_fields)),
                incomplete_reasons=tuple(sorted(check.incomplete_reasons)),
                comparison_dps=check.comparison_dps,
                comparison_basis=check.comparison_basis,
                basis_assertion_id=check.basis_assertion_id,
            )
            for check in value.checks
        ),
    )


def _fields(review: events.ReviewedEvent) -> dict[str, Any]:
    record = review.record
    terms = record.terms
    reference = None
    if record.citation is not None:
        link = urlsplit(record.source_url) if record.source_url is not None else None
        withheld = bool(link is not None and (link.query or link.fragment))
        reference = models.EventReference(
            citation=record.citation,
            url=None if withheld else record.source_url,
            url_withheld=withheld,
        )
    return {
        **terms.model_dump(),
        "workflow_status": record.review_status,
        "manual_locked": record.manual_locked,
        "manual_override": review.manual_override,
        "decision_kind": record.decision_kind,
        "candidate_revision_id": record.candidate_revision_id,
        "independent_origin_groups": (
            len(review.assessment.independent_origins) if review.assessment is not None else None
        ),
        "assessment": _assessment(review.assessment),
        "evidence": record.evidence,
        "reference": reference,
        "reason": record.reason,
        "created_at": record.created_at,
        "scope": "OWNER_EVENT_DECISION_ONLY",
        "current_use_scope": "REVALIDATION_REQUIRED",
        "document_verification": "NOT_ESTABLISHED",
        "eligibility_scope": "NOT_ESTABLISHED",
    }


def _current(review: events.ReviewedEvent) -> models.DividendEventRecord:
    record = review.record
    return models.DividendEventRecord(
        id=record.event_id,
        current_revision_id=record.revision_id,
        version=record.revision_no,
        **_fields(review),
    )


def _revision(review: events.ReviewedEvent) -> models.DividendEventRevisionRecord:
    record = review.record
    return models.DividendEventRevisionRecord(
        event_id=record.event_id,
        revision_id=record.revision_id,
        revision_no=record.revision_no,
        **_fields(review),
    )


def _current_row(con: Connection, owner: UUID, row: RowMapping) -> models.DividendEventRecord:
    identifier = UUID(row["id"])
    if str(identifier) != row["id"] or row["joined_security_id"] != row["security_id"]:
        raise ValueError("Invalid event identity")
    review = _owned(con, owner, identifier)
    record = review.record
    if (
        str(record.revision_id) != row["revision_id"]
        or record.revision_no != row["version"]
        or str(record.terms.security_id) != row["security_id"]
        or record.review_status != row["workflow_status"]
        or record.terms.ex_date != row["ex_date"]
    ):
        raise ValueError("Inconsistent event selection")
    return _current(review)


def _history_row(
    con: Connection, owner: UUID, identifier: UUID, row: RowMapping
) -> models.DividendEventRevisionRecord:
    number = row["revision_no"]
    if type(number) is not int:
        raise ValueError("Invalid revision number")
    review = _owned(con, owner, identifier, version=number)
    if str(review.record.revision_id) != row["id"]:
        raise ValueError("Inconsistent revision identity")
    return _revision(review)


def _terms(body: models.ManualEventCreate) -> DividendTerms:
    return DividendTerms.model_validate(body.model_dump(include=set(DividendTerms.model_fields)))


def _payload(body: Model) -> dict[str, Any]:
    payload = body.model_dump(mode="json")
    if payload.get("resolve_rejection_id") is None:
        # Preserve fingerprints and intent audits for requests recorded before this field existed.
        payload.pop("resolve_rejection_id", None)
    return payload


def _resolution_matches(review: events.ReviewedEvent, expected: UUID | None) -> bool:
    return (review.resolution.rejection_id if review.resolution is not None else None) == expected


def _binding(
    request: Request,
    headers: WriteDep,
    payload: dict[str, Any],
    record: events.EventRevision,
) -> dict[str, object]:
    return {
        "event_id": str(record.event_id),
        "revision_id": str(record.revision_id),
        "revision_no": record.revision_no,
        "route": f"{request.method} {request.url.path}",
        "key_sha256": digest(headers.key),
        "intent_sha256": digest(canonical(payload)),
    }


def _observed(
    con: Connection, owner: UUID, identifier: UUID, version: int, revision_id: UUID
) -> events.EventRevision:
    previous = _owned(con, owner, identifier).record
    check_version(previous.revision_no, version)
    if previous.revision_id != revision_id:
        raise ApiError(412, "PRECONDITION_FAILED", "The observed event changed; reload it")
    if version == 2_147_483_647:
        raise events.EventError("DIVIDEND_EVENT_VERSION_EXHAUSTED")
    return previous


def _audit_intent(
    con: Connection,
    auth: Auth,
    request: Request,
    headers: WriteDep,
    payload: dict[str, Any],
    record: events.EventRevision,
) -> None:
    audit(
        con,
        str(auth.owner.id),
        "dividend_event_revision",
        str(record.revision_id),
        "DIVIDEND_EVENT_HTTP_INTENT",
        request_id=str(record.request_id),
        after=_binding(request, headers, payload, record),
    )


def _check_intent(
    con: Connection,
    auth: Auth,
    request: Request,
    headers: WriteDep,
    payload: dict[str, Any],
    record: events.EventRevision,
) -> None:
    rows = con.execute(
        text("""
        SELECT owner_id,request_id,reason,before_sha256,after_sha256 FROM audit_events
        WHERE entity_type='dividend_event_revision' AND entity_id=:revision
          AND action='DIVIDEND_EVENT_HTTP_INTENT'
    """),
        {"revision": str(record.revision_id)},
    ).all()
    expected = (
        str(auth.owner.id),
        str(record.request_id),
        "",
        None,
        digest(canonical(_binding(request, headers, payload, record))),
    )
    if len(rows) != 1 or tuple(rows[0]) != expected:
        raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")


def _event_effects(
    con: Connection, owner: UUID, record: events.EventRevision
) -> writer.InvalidationScope:
    day = record.terms.ex_date
    if day is None:
        raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
    if record.revision_no > 1:
        previous = events.get(con, owner, record.event_id, version=record.revision_no - 1)
        if previous is None or previous.record.terms.ex_date is None:
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        day = min(day, previous.record.terms.ex_date)
    return writer._invalidation_scope(
        con, owner, record.terms.security_id, record.revision_id, "DIVIDEND_EVENT_CHANGED", day
    )


def _check_committed_decision(
    con: Connection,
    auth: Auth,
    request: Request,
    result: models.DividendEventRecord,
    replay: Callable[[Connection, Auth, models.DividendEventRecord], None],
    effects: list[writer.InvalidationScope],
) -> None:
    """Recheck a new decision after idempotency without changing historical replay."""
    replay(con, auth, result)
    fresh = writer.require_current_source(
        con,
        auth.owner.id,
        result.id,
        revision_id=result.current_revision_id,
        version=result.version,
    )
    if (
        type(result) is not models.DividendEventRecord
        or result.__dict__.keys() != models.DividendEventRecord.model_fields.keys()
        or _current(fresh).model_dump_json(warnings="error")
        != result.model_dump_json(warnings="error")
        or fresh.record.request_id != UUID(request.state.request_id)
    ):
        raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
    history = rejections.history(con, auth.owner.id, result.id)
    if history is None:
        raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
    if any(item.revision_id == fresh.record.revision_id for item in history):
        raise events.EventError("DIVIDEND_REJECTION_VERSION_CONFLICT")
    if len(effects) != 1 or _event_effects(con, auth.owner.id, fresh.record) != effects[0]:
        raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
    if fresh.record.revision_no > 1 and writer._has_financial_history(con, result.id):
        raise events.EventError("DIVIDEND_EVENT_PROJECTION_REQUIRED")


def _write_manual(
    request: Request,
    headers: WriteDep,
    body: models.ManualEventCreate,
    *,
    identifier: UUID | None,
    version: int | None,
) -> models.DividendEventRecord:
    payload = _payload(body)
    if version is not None:
        payload = {"event_version": version, **payload}
    terms = _terms(body)
    resolution_pin = (
        body.resolve_rejection_id if isinstance(body, models.ManualEventRevision) else None
    )
    effects: list[writer.InvalidationScope] = []

    def action(con: Connection, auth: Auth) -> models.DividendEventRecord:
        if identifier is None:
            event_id, next_version = uuid4(), 1
        else:
            assert version is not None and isinstance(body, models.ManualEventRevision)
            previous = _observed(con, auth.owner.id, identifier, version, body.revision_id)
            if previous.review_status == "WITHDRAWN" and not body.confirm_reopen:
                raise ApiError(
                    409, "DIVIDEND_EVENT_REOPEN_CONFIRMATION_REQUIRED", "Confirm reopening"
                )
            if previous.manual_locked and not body.confirm_unlock:
                raise ApiError(
                    409, "DIVIDEND_EVENT_UNLOCK_CONFIRMATION_REQUIRED", "Confirm unlocking"
                )
            event_id, next_version = identifier, version + 1
        intent = writer.EventIntent(
            event_id=event_id,
            revision_id=uuid4(),
            revision_no=next_version,
            kind="MANUAL",
            manual_override=isinstance(body, models.ManualDividendOverride),
            resolve_rejection_id=resolution_pin,
            terms=terms,
            citation=body.citation,
            source_url=body.source_url,
            reason=body.reason,
        )
        saved = writer.save(
            con, auth.owner.id, intent, at=now(), request_id=UUID(request.state.request_id)
        )
        result = _current(saved)
        effects.append(_event_effects(con, auth.owner.id, saved.record))
        _audit_intent(con, auth, request, headers, payload, saved.record)
        return result

    def replay(con: Connection, auth: Auth, cached: models.DividendEventRecord) -> None:
        expected = 1 if version is None else version + 1
        if cached.version != expected or (identifier is not None and cached.id != identifier):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        historical = events.get(con, auth.owner.id, cached.id, version=expected)
        if (
            historical is None
            or _current(historical) != cached
            or not _resolution_matches(historical, resolution_pin)
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        record = historical.record
        if (
            record.decision_kind != "MANUAL"
            or historical.manual_override != isinstance(body, models.ManualDividendOverride)
            or record.terms != terms
            or record.citation != body.citation
            or record.source_url != body.source_url
            or record.reason != body.reason
            or record.review_status
            != ("PROVISIONAL" if terms.adjustment_basis == "AS_DECLARED" else "INCOMPLETE")
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        if version is not None:
            assert isinstance(body, models.ManualEventRevision)
            previous = events.get(con, auth.owner.id, cached.id, version=version)
            if (
                previous is None
                or previous.record.revision_id != body.revision_id
                or (previous.record.manual_locked and not body.confirm_unlock)
                or (previous.record.review_status == "WITHDRAWN" and not body.confirm_reopen)
            ):
                raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        _check_intent(con, auth, request, headers, payload, record)

    try:
        return mutate(
            request,
            headers,
            payload,
            models.DividendEventRecord,
            action,
            status=201 if identifier is None else 200,
            reauth=True,
            validate_replay=replay,
            validate_commit=lambda con, auth, result: _check_committed_decision(
                con, auth, request, result, replay, effects
            ),
        )
    except events.EventError as error:
        raise _write_failure(error) from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None


def _write_candidate(
    request: Request,
    headers: WriteDep,
    body: models.CandidateEventCreate | models.CandidateEventRevision,
    *,
    identifier: UUID | None,
    version: int | None,
) -> models.DividendEventRecord:
    payload = _payload(body)
    if version is not None:
        payload = {"event_version": version, **payload}
    resolution_pin = (
        body.resolve_rejection_id if isinstance(body, models.CandidateEventRevision) else None
    )
    effects: list[writer.InvalidationScope] = []

    def action(con: Connection, auth: Auth) -> models.DividendEventRecord:
        if identifier is None:
            event_id, next_version = uuid4(), 1
        else:
            assert version is not None and isinstance(body, models.CandidateEventRevision)
            _observed(con, auth.owner.id, identifier, version, body.revision_id)
            event_id, next_version = identifier, version + 1
        try:
            candidate = candidates.require_current(
                con, auth.owner.id, body.candidate_id, version=body.candidate_version
            )
        except candidates.CandidateError as error:
            raise events.EventError(str(error)) from None
        if candidate.record.decision.id != body.candidate_revision_id:
            raise events.EventError("CANDIDATE_VERSION_CONFLICT")
        intent = writer.EventIntent(
            event_id=event_id,
            revision_id=uuid4(),
            revision_no=next_version,
            kind="CANDIDATE",
            resolve_rejection_id=resolution_pin,
            candidate_id=body.candidate_id,
            candidate_version=body.candidate_version,
            reason=body.reason,
        )
        saved = writer.save(
            con, auth.owner.id, intent, at=now(), request_id=UUID(request.state.request_id)
        )
        result = _current(saved)
        effects.append(_event_effects(con, auth.owner.id, saved.record))
        _audit_intent(con, auth, request, headers, payload, saved.record)
        return result

    def replay(con: Connection, auth: Auth, cached: models.DividendEventRecord) -> None:
        expected = 1 if version is None else version + 1
        if cached.version != expected or (identifier is not None and cached.id != identifier):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        historical = events.get(con, auth.owner.id, cached.id, version=expected)
        if (
            historical is None
            or _current(historical) != cached
            or not _resolution_matches(historical, resolution_pin)
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        record = historical.record
        if (
            record.decision_kind != "CANDIDATE"
            or record.candidate_revision_id != body.candidate_revision_id
            or record.reason != body.reason
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        try:
            candidate = candidates.get(
                con, auth.owner.id, body.candidate_id, version=body.candidate_version
            )
        except candidates.CandidateError:
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE") from None
        if candidate is None or candidate.record.decision.id != body.candidate_revision_id:
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        if version is not None:
            assert isinstance(body, models.CandidateEventRevision)
            previous = events.get(con, auth.owner.id, cached.id, version=version)
            if previous is None or previous.record.revision_id != body.revision_id:
                raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        _check_intent(con, auth, request, headers, payload, record)

    try:
        return mutate(
            request,
            headers,
            payload,
            models.DividendEventRecord,
            action,
            status=201 if identifier is None else 200,
            reauth=True,
            validate_replay=replay,
            validate_commit=lambda con, auth, result: _check_committed_decision(
                con, auth, request, result, replay, effects
            ),
        )
    except events.EventError as error:
        raise _write_failure(error) from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None


def _rejection_binding(
    request: Request,
    headers: WriteDep,
    payload: dict[str, Any],
    record: rejections.RejectionRecord,
) -> dict[str, object]:
    return {
        "event_id": str(record.event_id),
        "revision_id": str(record.revision_id),
        "revision_no": record.revision_no,
        "rejection_id": str(record.id),
        "route": f"{request.method} {request.url.path}",
        "key_sha256": digest(headers.key),
        "intent_sha256": digest(canonical(payload)),
    }


def _check_rejection_intent(
    con: Connection,
    auth: Auth,
    request: Request,
    headers: WriteDep,
    payload: dict[str, Any],
    record: rejections.RejectionRecord,
) -> None:
    rows = con.execute(
        text("""
        SELECT owner_id,request_id,reason,before_sha256,after_sha256,created_at FROM audit_events
        WHERE entity_type='dividend_rejection_http_intent' AND entity_id=:rejection
          AND action='DIVIDEND_REJECTION_HTTP_INTENT'
    """),
        {"rejection": str(record.id)},
    ).all()
    expected = (
        str(auth.owner.id),
        str(record.request_id),
        "",
        None,
        digest(canonical(_rejection_binding(request, headers, payload, record))),
    )
    if (
        len(rows) != 1
        or tuple(rows[0][:5]) != expected
        or events._time(rows[0].created_at) < record.created_at
    ):
        raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")


def _rejection_unavailable() -> ApiError:
    return ApiError(
        503, "DIVIDEND_REJECTION_HISTORY_UNAVAILABLE", "The rejection cannot be read safely"
    )


def _rejection_failure(error: rejections.RejectionError) -> ApiError:
    code = str(error)
    if code == "DIVIDEND_REJECTION_NOT_FOUND":
        return ApiError(404, "NOT_FOUND", "Dividend event not found")
    if code == "DIVIDEND_REJECTION_OWNER_UNAVAILABLE":
        return ApiError(401, "UNAUTHORIZED", "Authentication is required")
    if code == "DIVIDEND_REJECTION_VERSION_CONFLICT":
        return ApiError(412, "PRECONDITION_FAILED", "The observed event changed; reload it")
    if code in {
        "DIVIDEND_REVISION_ALREADY_REJECTED",
        "DIVIDEND_REJECTION_CONFLICT",
        "DIVIDEND_REJECTION_TIME_CONFLICT",
    }:
        return ApiError(409, code, "The rejection decision cannot be accepted")
    if code == "INVALID_DIVIDEND_REJECTION_SCOPE":
        return ApiError(422, code, "The rejection decision is invalid")
    return _rejection_unavailable()


def _rejection_effects(
    con: Connection,
    owner: UUID,
    event: events.EventRevision,
    record: rejections.RejectionRecord,
) -> writer.InvalidationScope:
    if event.terms.ex_date is None or (record.event_id, record.revision_id, record.revision_no) != (
        event.event_id,
        event.revision_id,
        event.revision_no,
    ):
        raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
    try:
        return writer._invalidation_scope(
            con,
            owner,
            event.terms.security_id,
            record.id,
            "DIVIDEND_REVISION_REJECTED",
            event.terms.ex_date,
        )
    except events.EventError:
        raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE") from None


def _write_rejection(
    request: Request,
    headers: WriteDep,
    body: models.RejectDividendRevision,
    *,
    identifier: UUID,
    version: int,
) -> models.DividendEventRecord:
    payload = {"event_version": version, **body.model_dump(mode="json")}
    effects: list[writer.InvalidationScope] = []

    def action(con: Connection, auth: Auth) -> models.DividendEventRecord:
        observed = _observed(con, auth.owner.id, identifier, version, body.revision_id)
        # A rejected event must remain resolvable until atomic reconciliation exists.
        if writer._has_financial_history(con, identifier):
            raise events.EventError("DIVIDEND_EVENT_PROJECTION_REQUIRED")
        intent = rejection_writer.RejectionIntent(
            id=uuid4(),
            event_id=identifier,
            revision_id=observed.revision_id,
            revision_no=version,
            citation=body.citation,
            source_url=body.evidence_url,
            reason=body.reason,
        )
        saved = rejection_writer.save(
            con, auth.owner.id, intent, request_id=UUID(request.state.request_id)
        )
        effects.append(_rejection_effects(con, auth.owner.id, observed, saved))
        audit(
            con,
            str(auth.owner.id),
            "dividend_rejection_http_intent",
            str(saved.id),
            "DIVIDEND_REJECTION_HTTP_INTENT",
            request_id=str(saved.request_id),
            after=_rejection_binding(request, headers, payload, saved),
        )
        _check_rejection_intent(con, auth, request, headers, payload, saved)
        return _current(_owned(con, auth.owner.id, identifier, version=version))

    def replay(con: Connection, auth: Auth, cached: models.DividendEventRecord) -> None:
        if cached.id != identifier or cached.version != version:
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        historical = events.get(con, auth.owner.id, identifier, version=version)
        retained = rejections.history(con, auth.owner.id, identifier)
        if historical is None or retained is None or _current(historical) != cached:
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        matching = [item for item in retained if item.revision_id == body.revision_id]
        if len(matching) != 1:
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        record = matching[0]
        if (
            historical.record.revision_id != body.revision_id
            or record.revision_no != version
            or record.citation != body.citation
            or record.source_url != body.evidence_url
            or record.reason != body.reason
        ):
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        _check_rejection_intent(con, auth, request, headers, payload, record)

    def commit(con: Connection, auth: Auth, result: models.DividendEventRecord) -> None:
        current = _owned(con, auth.owner.id, identifier)
        if (current.record.revision_id, current.record.revision_no) != (body.revision_id, version):
            raise events.EventError("DIVIDEND_EVENT_VERSION_CONFLICT")
        replay(con, auth, result)
        history = rejections.history(con, auth.owner.id, identifier)
        matching = [item for item in history or () if item.revision_id == body.revision_id]
        if (
            type(result) is not models.DividendEventRecord
            or result.__dict__.keys() != models.DividendEventRecord.model_fields.keys()
            or _current(current).model_dump_json(warnings="error")
            != result.model_dump_json(warnings="error")
            or len(matching) != 1
            or matching[0].request_id != UUID(request.state.request_id)
            or len(effects) != 1
        ):
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        if _rejection_effects(con, auth.owner.id, current.record, matching[0]) != effects[0]:
            raise rejections.RejectionError("DIVIDEND_REJECTION_HISTORY_UNAVAILABLE")
        if writer._has_financial_history(con, identifier):
            raise events.EventError("DIVIDEND_EVENT_PROJECTION_REQUIRED")

    try:
        return mutate(
            request,
            headers,
            payload,
            models.DividendEventRecord,
            action,
            reauth=True,
            validate_replay=replay,
            validate_commit=commit,
        )
    except rejections.RejectionError as error:
        raise _rejection_failure(error) from None
    except events.EventError as error:
        raise _write_failure(error) from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _rejection_unavailable() from None


def _write_cited_decision(
    request: Request,
    headers: WriteDep,
    body: models.DividendWithdrawal | models.AcceptDividendRevision,
    *,
    identifier: UUID,
    version: int,
) -> models.DividendEventRecord:
    payload = {"event_version": version, **_payload(body)}
    accepting = isinstance(body, models.AcceptDividendRevision)
    kind: events.DecisionKind = "VERIFY" if accepting else "WITHDRAW"
    source_url = (
        body.evidence_url if isinstance(body, models.AcceptDividendRevision) else body.source_url
    )
    effects: list[writer.InvalidationScope] = []

    def action(con: Connection, auth: Auth) -> models.DividendEventRecord:
        _observed(con, auth.owner.id, identifier, version, body.revision_id)
        if accepting:
            writer.require_current_source(
                con, auth.owner.id, identifier, revision_id=body.revision_id, version=version
            )
        intent = writer.EventIntent(
            event_id=identifier,
            revision_id=uuid4(),
            revision_no=version + 1,
            kind=kind,
            resolve_rejection_id=body.resolve_rejection_id,
            citation=body.citation,
            source_url=source_url,
            reason=body.reason,
        )
        saved = writer.save(
            con, auth.owner.id, intent, at=now(), request_id=UUID(request.state.request_id)
        )
        result = _current(saved)
        effects.append(_event_effects(con, auth.owner.id, saved.record))
        _audit_intent(con, auth, request, headers, payload, saved.record)
        return result

    def replay(con: Connection, auth: Auth, cached: models.DividendEventRecord) -> None:
        if cached.id != identifier or cached.version != version + 1:
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        historical = events.get(con, auth.owner.id, identifier, version=version + 1)
        if (
            historical is None
            or _current(historical) != cached
            or not _resolution_matches(historical, body.resolve_rejection_id)
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        record = historical.record
        if (
            record.decision_kind != kind
            or (accepting and (record.review_status != "VERIFIED" or not record.manual_locked))
            or record.citation != body.citation
            or record.source_url != source_url
            or record.reason != body.reason
        ):
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        previous = events.get(con, auth.owner.id, identifier, version=version)
        if previous is None or previous.record.revision_id != body.revision_id:
            raise events.EventError("DIVIDEND_EVENT_HISTORY_UNAVAILABLE")
        _check_intent(con, auth, request, headers, payload, record)

    def commit(con: Connection, auth: Auth, result: models.DividendEventRecord) -> None:
        if accepting:
            previous = _owned(con, auth.owner.id, identifier, version=version)
            writer._require_reviewed_source(con, auth.owner.id, previous)
        _check_committed_decision(con, auth, request, result, replay, effects)

    try:
        return mutate(
            request,
            headers,
            payload,
            models.DividendEventRecord,
            action,
            reauth=True,
            validate_replay=replay,
            validate_commit=commit,
        )
    except events.EventError as error:
        if accepting and str(error) in {
            "CANDIDATE_DISMISSED",
            "CANDIDATE_BASIS_CHANGED",
            "CANDIDATE_SOURCE_CHANGED",
            "DIVIDEND_EVENT_SOURCE_CHANGED",
            "DIVIDEND_EVENT_UNRESOLVED_BASIS",
        }:
            raise ApiError(409, str(error), "The event revision cannot be accepted") from None
        raise _write_failure(error) from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None


@router.post(
    "",
    status_code=201,
    operation_id="create_manual_dividend_event",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def create_manual_event(
    body: models.ManualEventCreate, request: Request, response: Response, headers: WriteDep
) -> models.DividendEventRecord:
    result = _write_manual(request, headers, body, identifier=None, version=None)
    response.headers["Location"] = f"/api/v1/dividends/events/{result.id}"
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.post(
    "/from-candidate",
    status_code=201,
    operation_id="create_dividend_event_from_candidate",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def create_from_candidate(
    body: models.CandidateEventCreate, request: Request, response: Response, headers: WriteDep
) -> models.DividendEventRecord:
    result = _write_candidate(request, headers, body, identifier=None, version=None)
    response.headers["Location"] = f"/api/v1/dividends/events/{result.id}"
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.post(
    "/{event_id}/from-candidate",
    operation_id="revise_dividend_event_from_candidate",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def revise_from_candidate(
    event_id: UUID,
    body: models.CandidateEventRevision,
    request: Request,
    response: Response,
    headers: WriteDep,
    version: DividendEventVersionDep,
) -> models.DividendEventRecord:
    result = _write_candidate(request, headers, body, identifier=event_id, version=version)
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.post(
    "/{event_id}/withdraw",
    operation_id="withdraw_dividend_event",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def withdraw_event(
    event_id: UUID,
    body: models.DividendWithdrawal,
    request: Request,
    response: Response,
    headers: WriteDep,
    version: DividendEventVersionDep,
) -> models.DividendEventRecord:
    result = _write_cited_decision(request, headers, body, identifier=event_id, version=version)
    response.headers["ETag"] = f'"{result.version}"'
    return result


@verification_router.post(
    "/{event_id}/verify",
    operation_id="verify_dividend_event",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def verify_dividend_event(
    event_id: UUID,
    body: models.VerificationDecision,
    request: Request,
    response: Response,
    headers: WriteDep,
    version: DividendEventVersionDep,
) -> models.DividendEventRecord:
    if isinstance(body, models.ManualDividendOverride):
        result = _write_manual(request, headers, body, identifier=event_id, version=version)
    elif isinstance(body, models.RejectDividendRevision):
        result = _write_rejection(request, headers, body, identifier=event_id, version=version)
    else:
        result = _write_cited_decision(request, headers, body, identifier=event_id, version=version)
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.patch(
    "/{event_id}",
    operation_id="revise_dividend_event",
    responses={409: {"model": Error}, 412: {"model": Error}},
)
def revise_manual_event(
    event_id: UUID,
    body: models.ManualEventRevision,
    request: Request,
    response: Response,
    headers: WriteDep,
    version: DividendEventVersionDep,
) -> models.DividendEventRecord:
    result = _write_manual(request, headers, body, identifier=event_id, version=version)
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.get("", operation_id="list_dividend_events")
def list_events(
    request: Request,
    auth: AuthDep,
    page: PageDep,
    security_id: UUID | None = None,
    workflow_status: events.ReviewStatus | None = None,
    from_date: IsoDate | None = None,
    to_date: IsoDate | None = None,
) -> Page[models.DividendEventRecord]:
    validate_date_page(page, from_date, to_date)
    try:
        with unit_of_work(request.app.state.engine) as con:
            if security_id is not None:
                security_row(con, str(security_id))
            rows = (
                con.execute(
                    text(r"""
                    SELECT e.id,e.security_id,e.current_revision_id,e.version,e.workflow_status,
                      r.id AS revision_id,r.ex_date,s.id AS joined_security_id
                    FROM dividend_events e
                    LEFT JOIN dividend_event_controls c ON c.event_id=e.id
                    LEFT JOIN dividend_event_revisions r ON r.id=e.current_revision_id
                    LEFT JOIN securities s ON s.id=e.security_id
                    WHERE (c.owner_id=:owner OR EXISTS(
                        SELECT 1 FROM dividend_event_revisions previous
                        JOIN audit_events a ON a.entity_id=previous.id
                        WHERE previous.event_id=e.id AND a.owner_id=:owner
                          AND a.entity_type='dividend_event_revision'
                          AND a.action='DIVIDEND_EVENT_REVISED'))
                      AND (:security IS NULL OR e.security_id=:security)
                      AND (:status IS NULL OR e.workflow_status=:status)
                      AND (:from_date IS NULL OR r.ex_date>=:from_date)
                      AND (:to_date IS NULL OR r.ex_date<=:to_date)
                      AND (e.id LIKE :search ESCAPE '\'
                        OR s.display_ticker LIKE :search ESCAPE '\'
                        OR s.name LIKE :search ESCAPE '\')
                      AND (:cursor_value IS NULL OR (r.ex_date,e.id)<(:cursor_value,:cursor_id))
                    ORDER BY r.ex_date DESC,e.id DESC LIMIT :limit
                """),
                    {
                        **page.params(),
                        "owner": str(auth.owner.id),
                        "security": str(security_id) if security_id is not None else None,
                        "status": workflow_status,
                        "from_date": from_date,
                        "to_date": to_date,
                    },
                )
                .mappings()
                .all()
            )
            # ponytail: verify each event chain; batch verified checkpoints if volumes grow.
            return paginate(
                rows, page, "ex_date", lambda row: _current_row(con, auth.owner.id, row)
            )
    except events.EventError:
        raise _unavailable() from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None


@router.get("/timeline", operation_id="list_dividend_event_timeline")
def timeline(
    request: Request,
    auth: AuthDep,
    page: PageDep,
    date_basis: Literal["EX_DATE", "PAY_DATE"],
    security_id: UUID | None = None,
    workflow_status: events.ReviewStatus | None = None,
    from_date: IsoDate | None = None,
    to_date: IsoDate | None = None,
) -> Page[models.DividendEventRecord]:
    """Page retained event dates, not a complete calendar or a financial grant."""
    validate_date_page(page, from_date, to_date)
    try:
        with unit_of_work(request.app.state.engine) as con:
            raw = con.connection.driver_connection
            if type(raw) is not sqlite3.Connection:
                raise ValueError("Unsupported event timeline connection")
            changes = raw.total_changes
            if security_id is not None:
                security_row(con, str(security_id))
            rows = (
                con.execute(
                    text(r"""
                        SELECT * FROM (
                            SELECT e.id,e.security_id,e.current_revision_id,e.version,
                              e.workflow_status,r.id AS revision_id,r.ex_date,r.pay_date,
                              s.id AS joined_security_id,
                              CASE WHEN :basis='EX_DATE' THEN r.ex_date ELSE r.pay_date END
                                AS timeline_date
                            FROM dividend_events e
                            LEFT JOIN dividend_event_controls c ON c.event_id=e.id
                            LEFT JOIN dividend_event_revisions r ON r.id=e.current_revision_id
                            LEFT JOIN securities s ON s.id=e.security_id
                            WHERE (c.owner_id=:owner OR EXISTS(
                                SELECT 1 FROM dividend_event_revisions previous
                                JOIN audit_events a ON a.entity_id=previous.id
                                WHERE previous.event_id=e.id AND a.owner_id=:owner
                                  AND a.entity_type='dividend_event_revision'
                                  AND a.action='DIVIDEND_EVENT_REVISED'))
                              AND (:security IS NULL OR e.security_id=:security)
                              AND (:status IS NULL OR e.workflow_status=:status)
                              AND (e.id LIKE :search ESCAPE '\'
                                OR s.display_ticker LIKE :search ESCAPE '\'
                                OR s.name LIKE :search ESCAPE '\')
                        )
                        WHERE timeline_date IS NOT NULL
                          AND (:from_date IS NULL OR timeline_date>=:from_date)
                          AND (:to_date IS NULL OR timeline_date<=:to_date)
                          AND (:cursor_value IS NULL
                            OR (timeline_date,id)<(:cursor_value,:cursor_id))
                        ORDER BY timeline_date DESC,id DESC LIMIT :limit
                    """),
                    {
                        **page.params(),
                        "basis": date_basis,
                        "owner": str(auth.owner.id),
                        "security": str(security_id) if security_id is not None else None,
                        "status": workflow_status,
                        "from_date": from_date,
                        "to_date": to_date,
                    },
                )
                .mappings()
                .all()
            )

            def convert(row: RowMapping) -> models.DividendEventRecord:
                try:
                    record = _current_row(con, auth.owner.id, row)
                except ApiError as error:
                    if error.status != 404:
                        raise
                    raise ValueError("Inconsistent selected event") from None
                selected = record.ex_date if date_basis == "EX_DATE" else record.pay_date
                if selected is None or selected != row["timeline_date"]:
                    raise ValueError("Inconsistent selected timeline date")
                return record

            # The extra row determines whether the continuation cursor is offered.
            checked = {row["id"]: convert(row) for row in rows}
            if len(checked) != len(rows):
                raise ValueError("Duplicate selected event")
            result = paginate(rows, page, "timeline_date", lambda row: checked[row["id"]])
            if raw.total_changes != changes:
                raise ValueError("Event timeline changed during the read")
            return result
    except (
        events.EventError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        OverflowError,
        SQLAlchemyError,
        PydanticSerializationError,
    ):
        raise _unavailable() from None


@router.get("/{event_id}", operation_id="get_dividend_event")
def get_event(
    event_id: UUID, request: Request, response: Response, auth: AuthDep
) -> models.DividendEventRecord:
    try:
        with unit_of_work(request.app.state.engine) as con:
            result = _current(_owned(con, auth.owner.id, event_id))
        response.headers["ETag"] = f'"{result.version}"'
        return result
    except events.EventError:
        raise _unavailable() from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None


@router.get("/{event_id}/revisions", operation_id="list_dividend_event_revisions")
def revisions(
    event_id: UUID, request: Request, auth: AuthDep, page: PageDep
) -> Page[models.DividendEventRevisionRecord]:
    validate_version_page(page)
    try:
        with unit_of_work(request.app.state.engine) as con:
            _owned(con, auth.owner.id, event_id)
            rows = (
                con.execute(
                    text(r"""
                    SELECT id,revision_no FROM dividend_event_revisions
                    WHERE event_id=:event
                      AND (id LIKE :search ESCAPE '\'
                        OR CAST(revision_no AS TEXT) LIKE :search ESCAPE '\')
                      AND (:cursor_value IS NULL OR (revision_no,id)<(:cursor_value,:cursor_id))
                    ORDER BY revision_no DESC,id DESC LIMIT :limit
                """),
                    {
                        **page.params(),
                        "event": str(event_id),
                        "cursor_value": int(page.cursor_value) if page.cursor_value else None,
                    },
                )
                .mappings()
                .all()
            )
            # ponytail: rescan each audited revision; add a single-pass reader if histories grow.
            return paginate(
                rows,
                page,
                "revision_no",
                lambda row: _history_row(con, auth.owner.id, event_id, row),
            )
    except events.EventError:
        raise _unavailable() from None
    except (ValueError, TypeError, KeyError, OverflowError, PydanticSerializationError):
        raise _unavailable() from None
