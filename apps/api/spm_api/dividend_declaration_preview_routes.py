"""Protected hypothetical declaration comparison, without storing a classification."""

import sqlite3
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic_core import PydanticSerializationError
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_declaration_assessment as comparison
import spm_api.dividend_event_service as events
import spm_api.observation_service as observations
from spm_api.db import unit_of_work
from spm_api.dividend_declaration_preview_models import (
    DeclarationPreviewResult,
    PublicDeclarationClaim,
)
from spm_api.errors import ApiError, Error
from spm_api.mutations import check_version
from spm_api.security import COOKIE, DividendEventVersionDep, WriteDep, read_auth, validate_csrf

router = APIRouter(
    tags=["Hypothetical dividend declaration preview"],
    responses={code: {"model": Error} for code in (401, 403, 404, 409, 412, 422, 503)},
)


def _unchanged(raw: sqlite3.Connection, changes: int) -> None:
    if raw.total_changes != changes:
        raise ValueError("Declaration preview changed during the read")


@router.post("/declaration-preview", operation_id="preview_dividend_declaration")
def declaration_preview(
    event_id: UUID,
    body: comparison.DeclarationInput,
    request: Request,
    headers: WriteDep,
    version: DividendEventVersionDep,
) -> DeclarationPreviewResult:
    """Compare explicit cited interpretations, not verified documents or income."""
    try:
        with unit_of_work(request.app.state.engine) as con:
            raw = con.connection.driver_connection
            if type(raw) is not sqlite3.Connection:
                raise ValueError("Unsupported declaration preview connection")
            changes = raw.total_changes
            auth = read_auth(con, request.cookies.get(COOKIE))
            validate_csrf(auth, headers.csrf)
            if (auth.owner.id, auth.session_id) != (headers.auth.owner.id, headers.auth.session_id):
                raise ApiError(401, "UNAUTHORIZED", "Sign in to continue")
            current = events.get(con, auth.owner.id, event_id)
            _unchanged(raw, changes)
            if current is None:
                raise ApiError(404, "NOT_FOUND", "Dividend event not found")
            if (
                not isinstance(current, events.ReviewedEvent)
                or current.record.owner_id != auth.owner.id
                or current.record.event_id != event_id
            ):
                raise ValueError("Inconsistent declaration event scope")
            if body.event_id != event_id:
                raise ApiError(422, "INVALID_DIVIDEND_DECLARATION_SCOPE", "Review the event scope")
            check_version(current.record.revision_no, version)
            if (
                body.revision_id != current.record.revision_id
                or body.revision_no != current.record.revision_no
            ):
                raise ApiError(412, "PRECONDITION_FAILED", "This event changed; reload it")
            checked_sources: set[UUID] = set()
            for claim in body.claims:
                pin = claim.source
                if pin is None or pin.observation_id in checked_sources:
                    continue
                source = observations.owned_original_dividend(
                    con, auth.owner.id, pin.observation_id
                )
                _unchanged(raw, changes)
                if source is None:
                    raise ApiError(404, "NOT_FOUND", "Source observation not found")
                if (
                    source.security_id != current.record.terms.security_id
                    or source.normalized_sha256 != pin.source_sha256
                ):
                    raise ApiError(
                        409,
                        "DIVIDEND_DECLARATION_SOURCE_CHANGED",
                        "Review the selected source",
                    )
                checked_sources.add(pin.observation_id)
            result = comparison.assess(body)
            if not isinstance(result, comparison.DeclarationAssessment) or (
                result.event_id,
                result.revision_id,
                result.revision_no,
                result.claims,
            ) != (event_id, body.revision_id, version, body.claims):
                raise ValueError("Inconsistent declaration comparison")
            claims = []
            for claim in result.claims:
                citation = observations.public_citation(claim.citation)
                link = urlsplit(claim.citation.url) if claim.citation.url is not None else None
                withheld = bool(link is not None and (link.query or link.fragment))
                if citation is None or (
                    citation.id,
                    citation.citation,
                    citation.reason,
                    citation.url,
                    citation.url_withheld,
                ) != (
                    claim.citation.id,
                    claim.citation.citation,
                    claim.citation.reason,
                    None if withheld else claim.citation.url,
                    withheld,
                ):
                    raise ValueError("Inconsistent public declaration citation")
                claims.append(
                    PublicDeclarationClaim(kind=claim.kind, citation=citation, source=claim.source)
                )
            answer = DeclarationPreviewResult(
                event_id=event_id,
                revision_id=result.revision_id,
                revision_no=result.revision_no,
                security_id=current.record.terms.security_id,
                state=result.state,
                claims=tuple(claims),
                scope=result.scope,
                history_completeness=result.history_completeness,
                source_visibility_scope="OWNER_VISIBLE_V1_WHEN_PINNED",
                source_link_scope=result.source_link_scope,
                current_use_scope="REVALIDATION_REQUIRED",
                document_verification=result.document_verification,
                eligibility_scope=result.eligibility_scope,
                payment_scope=result.payment_scope,
            )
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
            "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE",
            "The declaration preview cannot be read safely",
        ) from None
