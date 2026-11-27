"""Bounded source-only suggestions are not canonical event matches or financial grants."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from spm_api.dividend_candidates import HintReason
from spm_api.errors import Model
from spm_api.master_models import ProviderId
from spm_api.providers.base import OriginGroup

SourceHash = Annotated[
    str, Field(strict=True, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
]
SourceCurrency = Annotated[
    str, Field(strict=True, min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
]


class SuggestedSourcePin(Model):
    observation_id: UUID = Field(repr=False)
    source_sha256: SourceHash = Field(repr=False)


class SourceSuggestionRequest(Model):
    security_id: UUID = Field(repr=False)
    sources: Annotated[tuple[SuggestedSourcePin, ...], Field(min_length=2, max_length=100)] = Field(
        repr=False
    )

    @model_validator(mode="after")
    def distinct_sources(self) -> Self:
        if len({item.observation_id for item in self.sources}) != len(self.sources):
            raise ValueError("Each selected source must be distinct")
        return self


class SuggestedSource(SuggestedSourcePin):
    provider_id: ProviderId
    origin_group: OriginGroup
    source_currency: SourceCurrency | None


class SourceSuggestionHint(Model):
    left_observation_id: UUID = Field(repr=False)
    right_observation_id: UUID = Field(repr=False)
    reasons: Annotated[tuple[HintReason, ...], Field(min_length=1, max_length=7)]


class SourceSuggestionResult(Model):
    security_id: UUID = Field(repr=False)
    sources: Annotated[tuple[SuggestedSource, ...], Field(min_length=2, max_length=100)] = Field(
        repr=False
    )
    hints: Annotated[tuple[SourceSuggestionHint, ...], Field(max_length=4950)] = Field(repr=False)
    scope: Literal["SOURCE_SUGGESTIONS_ONLY"] = "SOURCE_SUGGESTIONS_ONLY"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
    current_use_scope: Literal["REVALIDATION_REQUIRED"] = "REVALIDATION_REQUIRED"
    event_match_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    document_verification: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    eligibility_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"

    @model_validator(mode="after")
    def consistent_hints(self) -> Self:
        ids = [str(source.observation_id) for source in self.sources]
        if ids != sorted(set(ids)):
            raise ValueError("Selected sources must be distinct and ordered")
        selected = set(ids)
        pairs = []
        for hint in self.hints:
            pair = (str(hint.left_observation_id), str(hint.right_observation_id))
            if pair[0] not in selected or pair[1] not in selected or pair[0] >= pair[1]:
                raise ValueError("Suggestion endpoints must be selected and ordered")
            if hint.reasons != tuple(sorted(set(hint.reasons))):
                raise ValueError("Suggestion reasons must be distinct and ordered")
            pairs.append(pair)
        if pairs != sorted(set(pairs)):
            raise ValueError("Suggestion pairs must be distinct and ordered")
        return self
