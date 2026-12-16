"""Read portfolio security references without claiming current positions or completeness."""

import hmac
from collections.abc import Callable
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Connection, text

from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_eligibility_service import recorded_fact_scope
from spm_api.errors import ApiError
from spm_api.holdings_models import PortfolioSecurityReferences, RecordedSecurityReference
from spm_api.master_service import owned_portfolio


def _unavailable() -> ApiError:
    return ApiError(
        503, "RECORDED_SECURITIES_UNAVAILABLE", "Recorded security references are unavailable"
    )


def get_recorded_securities(
    con: Connection,
    owner_id: UUID,
    portfolio_id: UUID,
    *,
    limit: int,
    after_security_id: UUID | None,
    expected_data_revision: str | None,
    expected_snapshot_token: str | None,
    fingerprint: Callable[[Any], str],
) -> PortfolioSecurityReferences:
    """List ever-referenced securities, including void and future facts, in one snapshot."""
    owner, portfolio = str(owner_id), str(portfolio_id)
    book = owned_portfolio(con, owner, portfolio)
    revision = book["data_revision"]
    if type(revision) is not int or not 0 <= revision <= INT64_MAX:
        raise _unavailable()
    if expected_data_revision is not None:
        if int(expected_data_revision) > INT64_MAX:
            raise ApiError(422, "INVALID_DATA_REVISION", "The data revision is invalid")
        if int(expected_data_revision) != revision:
            raise ApiError(
                409, "RECORDED_SECURITIES_CHANGED", "Recorded references changed; restart the read"
            )
    if after_security_id is not None and (
        expected_data_revision is None or expected_snapshot_token is None
    ):
        raise ApiError(
            422,
            "RECORDED_SECURITIES_PAGE_SCOPE_REQUIRED",
            "Continue with the first page's revision and snapshot token",
        )

    inconsistent = con.execute(
        text("""
        SELECT 1 WHERE EXISTS (
          SELECT 1 FROM accounts a LEFT JOIN brokers b ON b.id=a.broker_id
          WHERE a.portfolio_id=:portfolio AND (b.id IS NULL OR b.owner_id IS NOT :owner)
        ) OR EXISTS (
          SELECT 1 FROM trades t LEFT JOIN accounts a ON a.id=t.account_id
          WHERE (t.portfolio_id=:portfolio OR a.portfolio_id=:portfolio)
            AND (a.id IS NULL OR a.portfolio_id IS NOT t.portfolio_id)
        ) OR EXISTS (
          SELECT 1 FROM security_transfers t
          LEFT JOIN accounts a ON a.id=t.source_account_id
          LEFT JOIN accounts b ON b.id=t.target_account_id
          WHERE (t.portfolio_id=:portfolio OR a.portfolio_id=:portfolio
                 OR b.portfolio_id=:portfolio)
            AND (a.id IS NULL OR b.id IS NULL OR a.portfolio_id IS NOT t.portfolio_id
                 OR b.portfolio_id IS NOT t.portfolio_id OR t.source_account_id=t.target_account_id)
        )
    """),
        {"portfolio": portfolio, "owner": owner},
    ).first()
    if inconsistent is not None:
        raise _unavailable()

    rows = (
        con.execute(
            text("""
        WITH refs(security_id) AS (
          SELECT security_id FROM trades WHERE portfolio_id=:portfolio
          UNION
          SELECT security_id FROM security_transfers WHERE portfolio_id=:portfolio
        )
        SELECT r.security_id,s.id AS catalog_id,s.display_ticker,s.exchange_code,s.name,
               s.quote_currency,s.status,e.code AS exchange_id,e.market AS exchange_market
        FROM refs r LEFT JOIN securities s ON s.id=r.security_id
        LEFT JOIN exchanges e ON e.code=s.exchange_code ORDER BY r.security_id
    """),
            {"portfolio": portfolio},
        )
        .mappings()
        .all()
    )
    try:
        items: list[RecordedSecurityReference] = []
        for row in rows:
            identity = row["security_id"]
            if (
                not isinstance(identity, str)
                or str(UUID(identity)) != identity
                or row["catalog_id"] != identity
                or row["exchange_id"] != row["exchange_code"]
                or row["exchange_market"] not in {"HK", "US"}
                or (row["exchange_market"] == "US" and row["quote_currency"] != "USD")
            ):
                raise ValueError("Invalid recorded security identity")
            scope = recorded_fact_scope(con, owner, portfolio, identity)
            if scope.unverified_trades or scope.reviewed_creation_gap:
                raise ValueError("Unverified recorded fact lineage")
            items.append(
                RecordedSecurityReference(
                    security_id=identity,
                    display_ticker=row["display_ticker"],
                    exchange_code=row["exchange_code"],
                    name=row["name"],
                    quote_currency=row["quote_currency"],
                    status=row["status"],
                )
            )
    except (ValueError, TypeError, KeyError, ValidationError, OverflowError):
        raise _unavailable() from None
    token = fingerprint(
        {
            "domain": "RECORDED_PORTFOLIO_SECURITIES_V1",
            "owner": owner,
            "portfolio": portfolio,
            "data_revision": str(revision),
            "items": [item.model_dump(mode="json") for item in items],
        }
    )
    if expected_snapshot_token is not None and not hmac.compare_digest(
        expected_snapshot_token, token
    ):
        raise ApiError(
            409, "RECORDED_SECURITIES_CHANGED", "Recorded references changed; restart the read"
        )
    start = 0
    if after_security_id is not None:
        try:
            start = [item.security_id for item in items].index(after_security_id) + 1
        except ValueError:
            raise ApiError(
                422, "INVALID_CURSOR", "The security reference cursor is invalid"
            ) from None
    selected = items[start : start + limit]
    next_security = selected[-1].security_id if start + limit < len(items) else None
    return PortfolioSecurityReferences(
        portfolio_id=portfolio_id,
        data_revision=str(revision),
        snapshot_token=token,
        items=selected,
        next_after_security_id=next_security,
    )
