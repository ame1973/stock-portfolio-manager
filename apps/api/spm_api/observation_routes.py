"""Authenticated source-only observation lists do not fetch, reconcile or adopt financial facts."""

import sqlite3
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic_core import PydanticSerializationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import spm_api.dividend_candidates as suggestions
import spm_api.observation_service as service
from spm_api.db import unit_of_work
from spm_api.decimal_types import IsoDate
from spm_api.errors import ApiError, Error
from spm_api.master_models import ProviderId
from spm_api.master_service import security_row
from spm_api.observation_models import (
    DividendObservationRecord,
    ObservationPage,
    SplitObservationRecord,
)
from spm_api.observation_suggestion_models import (
    SourceSuggestionHint,
    SourceSuggestionRequest,
    SourceSuggestionResult,
    SuggestedSource,
)
from spm_api.pagination import PageDep
from spm_api.security import COOKIE, AuthDep, WriteDep, read_auth, validate_csrf

router = APIRouter(
    prefix="/api/v1",
    tags=["Source observations"],
    responses={code: {"model": Error} for code in (401, 403, 404, 422, 503)},
)


@router.get("/dividends/observations", operation_id="list_dividend_observations")
def dividends(
    request: Request,
    auth: AuthDep,
    page: PageDep,
    security_id: UUID | None = None,
    provider_id: ProviderId | None = None,
    from_date: IsoDate | None = None,
    to_date: IsoDate | None = None,
) -> ObservationPage[DividendObservationRecord]:
    with unit_of_work(request.app.state.engine) as con:
        return service.observations(
            con,
            page,
            "DIVIDENDS",
            service.as_dividend,
            security_id=security_id,
            provider_id=provider_id,
            from_date=from_date,
            to_date=to_date,
        )


def _unchanged(raw: sqlite3.Connection, changes: int) -> None:
    if raw.total_changes != changes:
        raise ValueError("Source suggestions changed during the read")


@router.post(
    "/dividends/observations/suggestions",
    operation_id="suggest_dividend_observation_pairs",
    responses={409: {"model": Error}},
)
def suggest_pairs(
    request: Request, headers: WriteDep, body: SourceSuggestionRequest
) -> SourceSuggestionResult:
    """Compare explicitly pinned source assertions without merging or writing them."""
    try:
        with unit_of_work(request.app.state.engine) as con:
            raw = con.connection.driver_connection
            if type(raw) is not sqlite3.Connection:
                raise ValueError("Unsupported source suggestion connection")
            changes = raw.total_changes
            auth = read_auth(con, request.cookies.get(COOKIE))
            validate_csrf(auth, headers.csrf)
            if (auth.owner.id, auth.session_id) != (headers.auth.owner.id, headers.auth.session_id):
                raise ApiError(401, "UNAUTHORIZED", "Sign in to continue")
            try:
                security_row(con, str(body.security_id))
            except ApiError:
                _unchanged(raw, changes)
                raise
            sources = []
            for pin in body.sources:
                visible = con.execute(
                    text("""
                        SELECT 1 FROM dividend_observations o
                        JOIN provider_observation_sightings sight
                          ON sight.dividend_observation_id=o.id
                        JOIN provider_runs r ON r.id=sight.run_id
                        WHERE o.id=:id AND o.provenance_version=1
                          AND r.owner_id=:owner AND r.provenance_version=1
                          AND r.operation='DIVIDENDS' AND r.status='OK_WITH_DATA'
                          AND r.security_id=o.security_id AND r.provider_id=o.provider_id
                          AND r.origin_group=o.origin_group
                        LIMIT 1
                    """),
                    {"id": str(pin.observation_id), "owner": str(auth.owner.id)},
                ).first()
                if visible is None:
                    _unchanged(raw, changes)
                    raise ApiError(404, "NOT_FOUND", "Source observation not found")
                source = service.original_dividend(con, pin.observation_id)
                if source is None:
                    raise ValueError("Selected source is unavailable")
                if (
                    source.security_id != body.security_id
                    or source.normalized_sha256 != pin.source_sha256
                ):
                    _unchanged(raw, changes)
                    raise ApiError(
                        409, "SOURCE_SUGGESTION_SCOPE_CHANGED", "Review the selected sources"
                    )
                sources.append(
                    suggestions.CandidateObservation(
                        observation_id=pin.observation_id, observation=source
                    )
                )
            compared = suggestions.suggest(sources)
            if compared.scope != "SUGGESTIONS_ONLY" or len(compared.seeds) != len(sources):
                raise ValueError("Inconsistent source suggestions")
            originals = {item.observation_id: item.observation for item in sources}
            checked = []
            for seed in compared.seeds:
                original = originals.get(seed.observation_id)
                if (
                    original is None
                    or seed.source_sha256 != original.normalized_sha256
                    or seed.provider_id != original.provider_id
                    or seed.origin_group != original.origin_group
                ):
                    raise ValueError("Inconsistent selected source")
                checked.append(
                    SuggestedSource(
                        observation_id=seed.observation_id,
                        source_sha256=seed.source_sha256,
                        provider_id=seed.provider_id,
                        origin_group=seed.origin_group,
                        source_currency=original.source_currency,
                    )
                )
            result = SourceSuggestionResult(
                security_id=body.security_id,
                sources=tuple(checked),
                hints=tuple(
                    SourceSuggestionHint(
                        left_observation_id=hint.left_observation_id,
                        right_observation_id=hint.right_observation_id,
                        reasons=tuple(sorted(hint.reasons)),
                    )
                    for hint in compared.hints
                ),
            )
            _unchanged(raw, changes)
            return result
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        OverflowError,
        SQLAlchemyError,
        PydanticSerializationError,
    ):
        raise ApiError(
            503, "SOURCE_SUGGESTIONS_UNAVAILABLE", "The sources cannot be compared safely"
        ) from None


@router.get("/providers/split-observations", operation_id="list_split_observations")
def splits(
    request: Request,
    auth: AuthDep,
    page: PageDep,
    security_id: UUID | None = None,
    provider_id: ProviderId | None = None,
    from_date: IsoDate | None = None,
    to_date: IsoDate | None = None,
) -> ObservationPage[SplitObservationRecord]:
    with unit_of_work(request.app.state.engine) as con:
        return service.observations(
            con,
            page,
            "SPLITS",
            service.as_split,
            security_id=security_id,
            provider_id=provider_id,
            from_date=from_date,
            to_date=to_date,
        )
