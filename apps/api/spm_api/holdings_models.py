"""Recorded holdings read models; no live valuation or complete-history assertion."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from spm_api.decimal_types import IsoDate
from spm_api.errors import Model
from spm_api.master_models import Currency


class RecordedHolding(Model):
    account_id: UUID
    quantity: str | None
    cost_hkd: str | None
    average_cost_hkd: str | None
    realized_hkd: str | None
    quality: Literal["RECORDED", "NEEDS_REVIEW"]
    reason: str | None


class PortfolioSecurityHoldings(Model):
    portfolio_id: UUID
    security_id: UUID
    exchange_code: str
    quote_currency: Currency
    as_of: IsoDate
    data_revision: str
    snapshot_token: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    items: list[RecordedHolding] = Field(max_length=100)
    next_after_account_id: UUID | None
    quality: Literal["RECORDED", "NEEDS_REVIEW"]
    reason: str | None
    scope: Literal["CURRENT_CORRECTED_RECORDED_LEDGER"] = "CURRENT_CORRECTED_RECORDED_LEDGER"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
