"""Read owner-scoped recorded positions from one consistent SQLite snapshot."""

import hmac
from collections.abc import Callable
from datetime import date
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from spm_api.audit import now
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_eligibility_service import recorded_ledger_scope
from spm_api.errors import ApiError
from spm_api.finance import FinanceError, Position
from spm_api.holdings_models import PortfolioSecurityHoldings, RecordedHolding
from spm_api.ledger_service import history_events
from spm_api.master_service import owned_portfolio, security_row
from spm_api.replay import Trade, Transfer, replay

HoldingQuality = Literal["RECORDED", "NEEDS_REVIEW"]


def _replayed(
    con: Connection, owner: str, portfolio: str, security: str, day: date
) -> tuple[dict[tuple[str, str], Position], str | None]:
    """Never expose a prefix as a current value if any required input needs review."""
    try:
        scope = recorded_ledger_scope(con, owner, portfolio, security)
        if scope.unverified_trades or scope.reviewed_creation_gap:
            return {}, "UNVERIFIED_TRADE_HISTORY"
        pending_fx = con.execute(
            text("""
            SELECT 1 FROM trades WHERE portfolio_id=:portfolio AND security_id=:security
            AND status='PENDING_FX' AND trade_date<=:day LIMIT 1
        """),
            {"portfolio": portfolio, "security": security, "day": day.isoformat()},
        ).first()
        if pending_fx is not None:
            return {}, "PENDING_TRADE_FX"
        events, unresolved = history_events(con, portfolio, security=security, as_of=day)
        accounts = set(scope.accounts)
        for event in events:
            operation = event.operation
            if isinstance(operation, Trade) and operation.account_id not in accounts:
                raise ValueError("Inconsistent trade account")
            if isinstance(operation, Transfer) and (
                operation.source_account_id not in accounts
                or operation.target_account_id not in accounts
            ):
                raise ValueError("Inconsistent transfer accounts")
        for action in unresolved:
            action_day = date.fromisoformat(action["effective_date"])
            before = replay(events, as_of=action_day, exclusive=True)
            if any(position.quantity > 0 for position in before.values()):
                return {}, "UNALLOCATED_ACTION"
        return replay(events, as_of=day), None
    except FinanceError as error:
        if error.code == "MISSING_FX":
            return {}, "MISSING_LOCKED_FX"
        if error.code == "NEEDS_REVIEW":
            return {}, "ACTION_REQUIRES_REVIEW"
        return {}, "RECORDED_HISTORY_UNAVAILABLE"
    except (ValueError, TypeError, KeyError, OverflowError):
        return {}, "RECORDED_HISTORY_UNAVAILABLE"


def get_holdings(
    con: Connection,
    owner_id: UUID,
    portfolio_id: UUID,
    security_id: UUID,
    *,
    as_of: str | None,
    limit: int,
    after_account_id: UUID | None,
    expected_data_revision: str | None,
    expected_snapshot_token: str | None,
    fingerprint: Callable[[Any], str],
) -> PortfolioSecurityHoldings:
    owner, portfolio, security = str(owner_id), str(portfolio_id), str(security_id)
    book = owned_portfolio(con, owner, portfolio)
    instrument = security_row(con, security)
    revision = book["data_revision"]
    if type(revision) is not int or not 0 <= revision <= INT64_MAX:
        raise ApiError(503, "HOLDINGS_UNAVAILABLE", "Recorded holdings are unavailable")
    if expected_data_revision is not None:
        if int(expected_data_revision) > INT64_MAX:
            raise ApiError(422, "INVALID_DATA_REVISION", "The data revision is invalid")
        if int(expected_data_revision) != revision:
            raise ApiError(409, "HOLDINGS_CHANGED", "Recorded holdings changed; restart the read")
    if after_account_id is not None and (
        as_of is None or expected_data_revision is None or expected_snapshot_token is None
    ):
        raise ApiError(
            422,
            "HOLDINGS_PAGE_SCOPE_REQUIRED",
            "Continue with the first page's date, revision and snapshot token",
        )
    timezone = con.execute(
        text("SELECT timezone FROM exchanges WHERE code=:code"),
        {"code": instrument["exchange_code"]},
    ).scalar_one()
    today = now().astimezone(ZoneInfo(timezone)).date()
    day = date.fromisoformat(as_of) if as_of is not None else today
    if day > today:
        raise ApiError(
            422, "FUTURE_HOLDINGS_DATE", "Holdings cannot be read for a future market date"
        )

    positions, reason = _replayed(con, owner, portfolio, security, day)
    accounts = (
        con.execute(
            text("""
        WITH candidates(account_id) AS (
          SELECT account_id FROM trades
          WHERE portfolio_id=:portfolio AND security_id=:security
            AND status IN ('ACTIVE','PENDING_FX') AND trade_date<=:day
          UNION
          SELECT source_account_id FROM security_transfers
          WHERE portfolio_id=:portfolio AND security_id=:security
            AND status='ACTIVE' AND is_current=1 AND transfer_date<=:day
          UNION
          SELECT target_account_id FROM security_transfers
          WHERE portfolio_id=:portfolio AND security_id=:security
            AND status='ACTIVE' AND is_current=1 AND transfer_date<=:day
        )
        SELECT a.id FROM accounts a JOIN candidates c ON c.account_id=a.id
        WHERE a.portfolio_id=:portfolio ORDER BY a.id
    """),
            {
                "portfolio": portfolio,
                "security": security,
                "day": day.isoformat(),
            },
        )
        .scalars()
        .all()
    )
    if reason is None and any((account, security) not in positions for account in accounts):
        reason = "RECORDED_HISTORY_UNAVAILABLE"
    items: list[RecordedHolding] = []
    for account in accounts:
        position = positions.get((account, security))
        row_reason = reason
        if row_reason is not None:
            items.append(
                RecordedHolding(
                    account_id=account,
                    quantity=None,
                    cost_hkd=None,
                    average_cost_hkd=None,
                    realized_hkd=None,
                    quality="NEEDS_REVIEW",
                    reason=row_reason,
                )
            )
        else:
            assert position is not None
            average = position.average_cost_hkd
            items.append(
                RecordedHolding(
                    account_id=account,
                    quantity=format(position.quantity, ".8f"),
                    cost_hkd=format(position.cost_hkd, "f"),
                    average_cost_hkd=format(average, "f") if average is not None else None,
                    realized_hkd=format(position.realized_hkd, "f"),
                    quality="RECORDED",
                    reason=None,
                )
            )
    quality: HoldingQuality = (
        "NEEDS_REVIEW" if reason or any(i.reason for i in items) else "RECORDED"
    )
    token = fingerprint(
        {
            "domain": "RECORDED_HOLDINGS_SNAPSHOT_V1",
            "owner": owner,
            "portfolio": portfolio,
            "security": security,
            "exchange": instrument["exchange_code"],
            "currency": instrument["quote_currency"],
            "as_of": day.isoformat(),
            "data_revision": str(revision),
            "quality": quality,
            "reason": reason,
            "items": [item.model_dump(mode="json") for item in items],
        }
    )
    if expected_snapshot_token is not None and not hmac.compare_digest(
        expected_snapshot_token, token
    ):
        raise ApiError(409, "HOLDINGS_CHANGED", "Recorded holdings changed; restart the read")
    start = 0
    if after_account_id is not None:
        try:
            start = accounts.index(str(after_account_id)) + 1
        except ValueError:
            raise ApiError(422, "INVALID_CURSOR", "The holdings cursor is invalid") from None
    selected = items[start : start + limit]
    next_account = selected[-1].account_id if start + limit < len(items) else None
    return PortfolioSecurityHoldings(
        portfolio_id=portfolio_id,
        security_id=security_id,
        exchange_code=instrument["exchange_code"],
        quote_currency=instrument["quote_currency"],
        as_of=day.isoformat(),
        data_revision=str(revision),
        snapshot_token=token,
        items=selected,
        next_after_account_id=next_account,
        quality=quality,
        reason=reason,
    )
