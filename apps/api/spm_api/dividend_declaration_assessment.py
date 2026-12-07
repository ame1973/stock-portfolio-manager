"""Compare explicitly cited declaration claims without authorizing financial use."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticSerializationError

from spm_api.cited_models import CitationInput
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_event_service import Reason, Version
from spm_api.errors import Model
from spm_api.observation_suggestion_models import SuggestedSourcePin
from spm_api.providers.base import EvidenceCitation

ClaimKind = Literal["DECLARED", "ESTIMATED", "UNKNOWN"]
AssessmentState = Literal[
    "OWNER_REPORTED_DECLARED", "OWNER_REPORTED_ESTIMATED", "CONFLICT", "UNKNOWN"
]


class DeclarationSourcePin(SuggestedSourcePin):
    """A caller-supplied observation pin, not a verified event association."""

    model_config = ConfigDict(frozen=True)


class DeclarationClaim(Model):
    """A cited interpretation of one physical event revision's declaration kind."""

    model_config = ConfigDict(frozen=True)

    kind: ClaimKind
    citation: EvidenceCitation = Field(
        repr=False,
        description="A caller-supplied citation; its reason cannot contain a NUL character.",
    )
    source: DeclarationSourcePin | None = Field(default=None, repr=False)

    @field_validator("citation")
    @classmethod
    def valid_owner_citation(cls, value: EvidenceCitation) -> EvidenceCitation:
        CitationInput(citation=value.citation, reason=value.reason, url=value.url)
        return value


class DeclarationInput(Model):
    """Explicit review input; neither its scope nor the citations have been authenticated."""

    model_config = ConfigDict(frozen=True)

    event_id: UUID = Field(repr=False)
    revision_id: UUID = Field(repr=False)
    revision_no: Version
    claims: Annotated[tuple[DeclarationClaim, ...], Field(max_length=100)] = Field(repr=False)

    @field_validator("claims")
    @classmethod
    def distinct_citations_and_consistent_sources(
        cls, value: tuple[DeclarationClaim, ...]
    ) -> tuple[DeclarationClaim, ...]:
        if len({claim.citation.id for claim in value}) != len(value):
            raise ValueError("Citations must be distinct")
        sources: dict[UUID, str] = {}
        for claim in value:
            if claim.source is not None:
                previous = sources.setdefault(
                    claim.source.observation_id, claim.source.source_sha256
                )
                if previous != claim.source.source_sha256:
                    raise ValueError("Source pins must agree")
        return tuple(sorted(value, key=lambda claim: str(claim.citation.id)))


@dataclass(frozen=True, slots=True)
class DeclarationAssessment:
    """A comparison of supplied claims, not a recorded or verified event classification."""

    event_id: UUID = field(repr=False)
    revision_id: UUID = field(repr=False)
    revision_no: int
    state: AssessmentState
    claims: tuple[DeclarationClaim, ...] = field(repr=False)
    scope: Literal["CITED_INPUT_ONLY"] = "CITED_INPUT_ONLY"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
    source_link_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    document_verification: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    eligibility_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    payment_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"


def assess(value: DeclarationInput) -> DeclarationAssessment:
    """Summarize selected interpretations; do not infer facts from dates or workflow status."""
    try:
        if not isinstance(value, DeclarationInput):
            raise ValueError
        checked = DeclarationInput.model_validate(value.model_dump(warnings="error"))
        kinds = {claim.kind for claim in checked.claims}
        state: AssessmentState
        if {"DECLARED", "ESTIMATED"}.issubset(kinds):
            state = "CONFLICT"
        elif not kinds or "UNKNOWN" in kinds:
            state = "UNKNOWN"
        elif "DECLARED" in kinds:
            state = "OWNER_REPORTED_DECLARED"
        else:
            state = "OWNER_REPORTED_ESTIMATED"
        return DeclarationAssessment(
            event_id=checked.event_id,
            revision_id=checked.revision_id,
            revision_no=checked.revision_no,
            state=state,
            claims=checked.claims,
        )
    except (ValueError, TypeError, OverflowError, PydanticSerializationError):
        raise ValueError("INVALID_DIVIDEND_DECLARATION_INPUT") from None


ReviewNumber = Annotated[int, Field(strict=True, ge=1, le=INT64_MAX)]


class DeclarationHistoryError(ValueError):
    """Report a fixed code without exposing supplied citations or owner information."""


class DeclarationReviewScope(Model):
    """A supplied owner and physical revision, not authenticated ownership."""

    model_config = ConfigDict(frozen=True)

    owner_id: UUID = Field(repr=False)
    event_id: UUID = Field(repr=False)
    revision_id: UUID = Field(repr=False)
    revision_no: Version


class DeclarationReview(Model):
    """One supplied replacement snapshot; its audit identity is not an audit proof."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(repr=False)
    owner_id: UUID = Field(repr=False)
    review_no: ReviewNumber
    previous_id: UUID | None = Field(repr=False)
    request_id: UUID = Field(repr=False)
    audit_id: UUID = Field(repr=False)
    created_at: Annotated[AwareDatetime, Field(strict=True, repr=False)]
    reason: Reason = Field(repr=False)
    input: DeclarationInput = Field(repr=False)

    @field_validator("created_at")
    @classmethod
    def canonical_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("Review time must be UTC")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def predecessor(self) -> Self:
        if (self.review_no == 1) != (self.previous_id is None) or self.previous_id == self.id:
            raise ValueError("A review must identify its predecessor")
        return self


@dataclass(frozen=True, slots=True)
class DeclarationReviewSelection:
    """A selection over supplied snapshots, without claiming history is complete."""

    review_scope: DeclarationReviewScope = field(repr=False)
    head_no: int
    head_id: UUID | None = field(repr=False)
    selected: DeclarationReview | None = field(repr=False)
    assessment: DeclarationAssessment | None = field(repr=False)
    scope: Literal["SUPPLIED_REVIEW_CHAIN_ONLY"] = "SUPPLIED_REVIEW_CHAIN_ONLY"
    history_completeness: Literal["UNVERIFIED"] = "UNVERIFIED"
    authentication_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    current_use_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    source_link_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    document_verification: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    eligibility_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"
    payment_scope: Literal["NOT_ESTABLISHED"] = "NOT_ESTABLISHED"


def select_reviews(
    scope: DeclarationReviewScope,
    reviews: Sequence[DeclarationReview],
    *,
    review_no: int | None = None,
) -> DeclarationReviewSelection:
    """Check every supplied successor before selecting a snapshot or clean absence."""
    try:
        if not isinstance(scope, DeclarationReviewScope):
            raise ValueError
        checked_scope = DeclarationReviewScope.model_validate(scope.model_dump(warnings="error"))
        if not isinstance(reviews, Sequence) or isinstance(reviews, (str, bytes)):
            raise ValueError
        if review_no is not None and (
            type(review_no) is not int or not 1 <= review_no <= INT64_MAX
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError, OverflowError, PydanticSerializationError):
        raise DeclarationHistoryError("INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE") from None

    try:
        records: list[DeclarationReview] = []
        identities: set[UUID] = set()
        requests: set[UUID] = set()
        audits: set[UUID] = set()
        sources: dict[UUID, str] = {}
        for number, item in enumerate(reviews, 1):
            if not isinstance(item, DeclarationReview):
                raise ValueError
            record = DeclarationReview.model_validate(item.model_dump(warnings="error"))
            previous = records[-1] if records else None
            if (
                record != item
                or record.review_no != number
                or record.previous_id != (previous.id if previous else None)
                or record.id in identities
                or record.request_id in requests
                or record.audit_id in audits
                or record.owner_id != checked_scope.owner_id
                or (
                    record.input.event_id,
                    record.input.revision_id,
                    record.input.revision_no,
                )
                != (checked_scope.event_id, checked_scope.revision_id, checked_scope.revision_no)
                or (previous is not None and record.created_at < previous.created_at)
            ):
                raise ValueError
            for claim in record.input.claims:
                if claim.source is not None:
                    original = sources.setdefault(
                        claim.source.observation_id, claim.source.source_sha256
                    )
                    if original != claim.source.source_sha256:
                        raise ValueError
            identities.add(record.id)
            requests.add(record.request_id)
            audits.add(record.audit_id)
            records.append(record)
        head = records[-1] if records else None
        chosen = (
            head
            if review_no is None
            else records[review_no - 1]
            if review_no <= len(records)
            else None
        )
        return DeclarationReviewSelection(
            review_scope=checked_scope,
            head_no=head.review_no if head else 0,
            head_id=head.id if head else None,
            selected=chosen,
            assessment=assess(chosen.input) if chosen else None,
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        PydanticSerializationError,
    ):
        raise DeclarationHistoryError("DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE") from None
