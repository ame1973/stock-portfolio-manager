"""Private, read-only recorded holdings for one portfolio and security."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request

from spm_api.db import unit_of_work
from spm_api.decimal_types import IsoDate
from spm_api.errors import Error
from spm_api.holdings_models import PortfolioSecurityHoldings, PortfolioSecurityReferences
from spm_api.holdings_service import get_holdings
from spm_api.mutations import sensitive_fingerprint
from spm_api.recorded_securities_service import get_recorded_securities
from spm_api.security import AuthDep

router = APIRouter(
    prefix="/api/v1",
    tags=["Holdings"],
    responses={code: {"model": Error} for code in (401, 403, 404, 409, 422, 503)},
)


@router.get(
    "/portfolios/{portfolio_id}/securities/{security_id}/holdings",
    operation_id="get_recorded_holdings",
)
def holdings(
    portfolio_id: UUID,
    security_id: UUID,
    request: Request,
    auth: AuthDep,
    as_of: Annotated[IsoDate | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    after_account_id: UUID | None = None,
    expected_data_revision: Annotated[str | None, Query(pattern=r"^(0|[1-9][0-9]{0,18})$")] = None,
    expected_snapshot_token: Annotated[
        str | None, Header(alias="X-Holdings-Snapshot", pattern=r"^[0-9a-f]{64}$")
    ] = None,
) -> PortfolioSecurityHoldings:
    with unit_of_work(request.app.state.engine) as con:
        return get_holdings(
            con,
            auth.owner.id,
            portfolio_id,
            security_id,
            as_of=as_of,
            limit=limit,
            after_account_id=after_account_id,
            expected_data_revision=expected_data_revision,
            expected_snapshot_token=expected_snapshot_token,
            fingerprint=lambda value: sensitive_fingerprint(request, value),
        )


@router.get(
    "/portfolios/{portfolio_id}/recorded-securities",
    operation_id="list_recorded_portfolio_securities",
)
def recorded_portfolio_securities(
    portfolio_id: UUID,
    request: Request,
    auth: AuthDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    after_security_id: UUID | None = None,
    expected_data_revision: Annotated[str | None, Query(pattern=r"^(0|[1-9][0-9]{0,18})$")] = None,
    expected_snapshot_token: Annotated[
        str | None, Header(alias="X-Holdings-Snapshot", pattern=r"^[0-9a-f]{64}$")
    ] = None,
) -> PortfolioSecurityReferences:
    with unit_of_work(request.app.state.engine) as con:
        return get_recorded_securities(
            con,
            auth.owner.id,
            portfolio_id,
            limit=limit,
            after_security_id=after_security_id,
            expected_data_revision=expected_data_revision,
            expected_snapshot_token=expected_snapshot_token,
            fingerprint=lambda value: sensitive_fingerprint(request, value),
        )
