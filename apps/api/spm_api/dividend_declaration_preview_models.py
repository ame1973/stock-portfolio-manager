"""Private declaration-preview contracts retain no verification or payment authority."""

from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, model_validator

from spm_api.dividend_declaration_assessment import (
    AssessmentState,
    ClaimKind,
    DeclarationClaim,
    DeclarationInput,
    DeclarationSourcePin,
    assess,
)
from spm_api.dividend_event_service import Version
from spm_api.errors import Model
from spm_api.observation_models import PublicCitation
from spm_api.providers.base import EvidenceCitation


class PublicDeclarationClaim(Model):
    kind: ClaimKind
    citation: PublicCitation = Field(repr=False)
    source: DeclarationSourcePin | None = Field(repr=False)

    @model_validator(mode="after")
    def private_url_is_withheld(self) -> Self:
        if self.citation.url is not None:
            link = urlsplit(self.citation.url)
            if self.citation.url_withheld or link.query or link.fragment:
                raise ValueError("Private citation URL cannot be returned")
        return self


class DeclarationPreviewResult(Model):
    event_id: UUID = Field(repr=False)
    revision_id: UUID = Field(repr=False)
    revision_no: Version
    security_id: UUID = Field(repr=False)
    state: AssessmentState
    claims: Annotated[tuple[PublicDeclarationClaim, ...], Field(max_length=100)] = Field(repr=False)
    scope: Literal["CITED_INPUT_ONLY"]
    history_completeness: Literal["UNVERIFIED"]
    source_visibility_scope: Literal["OWNER_VISIBLE_V1_WHEN_PINNED"]
    source_link_scope: Literal["NOT_ESTABLISHED"]
    current_use_scope: Literal["REVALIDATION_REQUIRED"]
    document_verification: Literal["NOT_ESTABLISHED"]
    eligibility_scope: Literal["NOT_ESTABLISHED"]
    payment_scope: Literal["NOT_ESTABLISHED"]

    @model_validator(mode="after")
    def consistent_selected_claims(self) -> Self:
        ids = [str(item.citation.id) for item in self.claims]
        if ids != sorted(set(ids)):
            raise ValueError("Selected citations must be distinct and ordered")
        claims = tuple(
            DeclarationClaim(
                kind=item.kind,
                citation=EvidenceCitation(
                    id=item.citation.id,
                    citation=item.citation.citation,
                    reason=item.citation.reason,
                    url=item.citation.url,
                ),
                source=item.source,
            )
            for item in self.claims
        )
        expected = assess(
            DeclarationInput(
                event_id=self.event_id,
                revision_id=self.revision_id,
                revision_no=self.revision_no,
                claims=claims,
            )
        )
        if self.state != expected.state:
            raise ValueError("The declaration assessment is inconsistent")
        return self
