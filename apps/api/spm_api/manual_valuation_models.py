"""Ephemeral owner-entered quote and FX inputs for one recorded holdings page."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, field_validator, model_validator

from spm_api.decimal_types import INT64_MAX, FxRate, IsoDate, Money, PositiveQuantity
from spm_api.errors import Model
from spm_api.master_models import Currency

ManualSource = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=100)
]
Ordinal = Annotated[str, StringConstraints(strict=True, pattern=r"^(0|[1-9][0-9]{0,18})$")]
SnapshotToken = Annotated[
    str, StringConstraints(strict=True, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
]


class ManualQuote(Model):
    price: PositiveQuantity = Field(repr=False)
    as_of: IsoDate
    source: ManualSource = Field(repr=False)

    @field_validator("source")
    @classmethod
    def no_control_characters(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Source must not contain control characters")
        return value


class ManualFx(Model):
    rate: FxRate = Field(repr=False)
    as_of: IsoDate
    source: ManualSource = Field(repr=False)

    @field_validator("source")
    @classmethod
    def no_control_characters(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Source must not contain control characters")
        return value


class ManualValuationInput(Model):
    as_of: IsoDate
    quote_currency: Currency
    holdings_revision: Ordinal
    holdings_snapshot_token: SnapshotToken = Field(repr=False)
    after_account_id: UUID | None = Field(repr=False)
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 25
    quote: ManualQuote | None = Field(repr=False)
    fx: ManualFx | None = Field(repr=False)

    @model_validator(mode="after")
    def valid_scope(self) -> Self:
        if int(self.holdings_revision) > INT64_MAX:
            raise ValueError("Invalid holdings revision")
        if self.quote is not None and self.quote.as_of > self.as_of:
            raise ValueError("Quote cannot be later than the valuation date")
        if self.fx is not None and self.fx.as_of > self.as_of:
            raise ValueError("FX cannot be later than the valuation date")
        if self.quote_currency == "HKD" and self.fx is not None:
            raise ValueError("HKD uses identity FX and cannot take a USD rate")
        return self


ManualValuationQuality = Literal[
    "MANUAL_ON_DATE", "STALE", "MISSING_QUOTE", "MISSING_FX", "NEEDS_REVIEW"
]


class ManualValuationItem(Model):
    account_id: UUID
    market_value_hkd: Money | None = Field(repr=False)
    unrealized_hkd: Money | None = Field(repr=False)
    quality: ManualValuationQuality
    reason: str | None


class ManualValuationResult(Model):
    portfolio_id: UUID
    security_id: UUID
    as_of: IsoDate
    quote_currency: Currency
    holdings_revision: Ordinal
    holdings_snapshot_token: SnapshotToken = Field(repr=False)
    after_account_id: UUID | None = Field(repr=False)
    quote: ManualQuote | None = Field(repr=False)
    fx: ManualFx | None = Field(repr=False)
    quote_quality: Literal["MISSING", "ON_DATE", "STALE"]
    fx_quality: Literal["IDENTITY", "MISSING", "ON_DATE", "STALE"]
    calculated_at: str
    holdings_quality: Literal["RECORDED", "NEEDS_REVIEW"]
    items: list[ManualValuationItem] = Field(max_length=100, repr=False)
    input_origin: Literal["MANUAL"] = "MANUAL"
    scope: Literal["EPHEMERAL_MANUAL_VALUATION_ONLY"] = "EPHEMERAL_MANUAL_VALUATION_ONLY"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
    source_verification: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    aggregation: Literal["NOT_PROVIDED"] = "NOT_PROVIDED"
