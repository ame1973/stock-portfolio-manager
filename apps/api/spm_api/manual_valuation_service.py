"""Calculate display-only valuations without writing facts or persisting manual inputs."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Connection

from spm_api.audit import stamp
from spm_api.errors import ApiError
from spm_api.finance import Position, value_position
from spm_api.holdings_service import get_holdings
from spm_api.manual_valuation_models import (
    ManualValuationInput,
    ManualValuationItem,
    ManualValuationQuality,
    ManualValuationResult,
)


def preview_manual_valuation(
    con: Connection,
    owner_id: UUID,
    portfolio_id: UUID,
    security_id: UUID,
    body: ManualValuationInput,
    *,
    fingerprint: Callable[[Any], str],
) -> ManualValuationResult:
    """Revalidate the full holdings snapshot; never adopt an input or publish partial replay."""
    holdings = get_holdings(
        con,
        owner_id,
        portfolio_id,
        security_id,
        as_of=body.as_of,
        limit=body.limit,
        after_account_id=body.after_account_id,
        expected_data_revision=body.holdings_revision,
        expected_snapshot_token=body.holdings_snapshot_token,
        fingerprint=fingerprint,
    )
    if holdings.quote_currency != body.quote_currency:
        raise ApiError(422, "CURRENCY_MISMATCH", "Quote currency does not match the security")
    quote_quality: Literal["MISSING", "ON_DATE", "STALE"] = (
        "MISSING" if body.quote is None else "STALE" if body.quote.as_of < body.as_of else "ON_DATE"
    )
    fx_quality: Literal["IDENTITY", "MISSING", "ON_DATE", "STALE"] = (
        "IDENTITY"
        if body.quote_currency == "HKD"
        else "MISSING"
        if body.fx is None
        else "STALE"
        if body.fx.as_of < body.as_of
        else "ON_DATE"
    )
    items = []
    for holding in holdings.items:
        quality: ManualValuationQuality
        reason: str | None
        market: str | None = None
        unrealized: str | None = None
        if holdings.quality != "RECORDED" or holding.quality != "RECORDED":
            quality, reason = "NEEDS_REVIEW", holding.reason or holdings.reason
        elif body.quote is None:
            quality, reason = "MISSING_QUOTE", "MISSING_QUOTE"
        elif body.quote_currency == "USD" and body.fx is None:
            quality, reason = "MISSING_FX", "MISSING_FX"
        else:
            if holding.quantity is None or holding.cost_hkd is None:
                raise ApiError(503, "HOLDINGS_UNAVAILABLE", "Recorded holdings are unavailable")
            position = Position(Decimal(holding.quantity), Decimal(holding.cost_hkd))
            valued = value_position(
                position,
                Decimal(body.quote.price),
                body.quote_currency,
                Decimal(body.fx.rate) if body.fx is not None else None,
            )
            if valued.market_value_hkd is None or valued.unrealized_hkd is None:
                raise ApiError(503, "VALUATION_UNAVAILABLE", "The valuation cannot be read safely")
            market, unrealized = (
                format(valued.market_value_hkd, "f"),
                format(valued.unrealized_hkd, "f"),
            )
            quality = "STALE" if "STALE" in (quote_quality, fx_quality) else "MANUAL_ON_DATE"
            reason = "INPUT_BEFORE_VALUATION_DATE" if quality == "STALE" else None
        items.append(
            ManualValuationItem(
                account_id=holding.account_id,
                market_value_hkd=market,
                unrealized_hkd=unrealized,
                quality=quality,
                reason=reason,
            )
        )
    return ManualValuationResult(
        portfolio_id=portfolio_id,
        security_id=security_id,
        as_of=holdings.as_of,
        quote_currency=holdings.quote_currency,
        holdings_revision=holdings.data_revision,
        holdings_snapshot_token=holdings.snapshot_token,
        after_account_id=body.after_account_id,
        quote=body.quote,
        fx=body.fx,
        quote_quality=quote_quality,
        fx_quality=fx_quality,
        calculated_at=stamp(),
        holdings_quality=holdings.quality,
        items=items,
    )
