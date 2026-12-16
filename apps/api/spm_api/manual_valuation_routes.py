"""Authenticated, no-write manual valuation preview."""

from uuid import UUID

from fastapi import APIRouter, Request

from spm_api.db import unit_of_work
from spm_api.errors import Error
from spm_api.manual_valuation_models import ManualValuationInput, ManualValuationResult
from spm_api.manual_valuation_service import preview_manual_valuation
from spm_api.mutations import sensitive_fingerprint
from spm_api.security import WriteDep

router = APIRouter(
    prefix="/api/v1",
    tags=["Manual valuation"],
    responses={code: {"model": Error} for code in (401, 403, 404, 409, 422, 503)},
)


@router.post(
    "/portfolios/{portfolio_id}/securities/{security_id}/valuation-preview",
    operation_id="preview_manual_valuation",
)
def manual_valuation_preview(
    portfolio_id: UUID,
    security_id: UUID,
    body: ManualValuationInput,
    request: Request,
    headers: WriteDep,
) -> ManualValuationResult:
    with unit_of_work(request.app.state.engine) as con:
        return preview_manual_valuation(
            con,
            headers.auth.owner.id,
            portfolio_id,
            security_id,
            body,
            fingerprint=lambda value: sensitive_fingerprint(request, value),
        )
