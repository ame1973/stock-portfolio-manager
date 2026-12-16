"""Recorded holdings read models; no live valuation or complete-history assertion."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from spm_api.decimal_types import IsoDate
from spm_api.errors import Model
from spm_api.master_models import Currency, SecurityStatus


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


class RecordedSecurityReference(Model):
    security_id: UUID
    display_ticker: str
    exchange_code: str
    name: str
    quote_currency: Currency
    status: SecurityStatus


class PortfolioSecurityReferences(Model):
    portfolio_id: UUID
    data_revision: str
    snapshot_token: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    items: list[RecordedSecurityReference] = Field(max_length=100)
    next_after_security_id: UUID | None
    scope: Literal["RECORDED_SECURITY_REFERENCES_ONLY"] = "RECORDED_SECURITY_REFERENCES_ONLY"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
    current_position: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
