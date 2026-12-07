"""Compare explicitly cited declaration claims without authorizing financial use."""

from dataclasses import dataclass, field
from typing import Annotated, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, field_validator
from pydantic_core import PydanticSerializationError

from spm_api.cited_models import CitationInput
from spm_api.dividend_event_service import Version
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
