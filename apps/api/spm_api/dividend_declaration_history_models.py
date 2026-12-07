"""Public recorded declaration reviews retain explicit unverified scopes."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from spm_api.dividend_declaration_preview_models import DeclarationPreviewResult
from spm_api.dividend_event_service import Reason, Version
from spm_api.dividend_tax_models import Ordinal, PositiveOrdinal
from spm_api.errors import Model


class RecordedDeclarationReview(Model):
    """A recorded selected interpretation, not proof of a document or payment."""

    id: UUID = Field(repr=False)
    review_no: PositiveOrdinal = Field(json_schema_extra={"pattern": r"^[1-9][0-9]{0,18}$"})
    previous_id: UUID | None = Field(repr=False)
    reason: Reason = Field(repr=False)
    created_at: AwareDatetime
    assessment: DeclarationPreviewResult = Field(repr=False)

    @model_validator(mode="after")
    def consistent_predecessor(self) -> Self:
        if (self.review_no == "1") != (self.previous_id is None) or self.previous_id == self.id:
            raise ValueError("The recorded review predecessor is inconsistent")
        return self


class RecordedDeclarationSelection(Model):
    """One selected retained review and its observed revision-scoped head."""

    event_id: UUID = Field(repr=False)
    revision_id: UUID = Field(repr=False)
    revision_no: Version
    security_id: UUID = Field(repr=False)
    head_no: Ordinal
    head_id: UUID | None = Field(repr=False)
    selected: RecordedDeclarationReview | None = Field(repr=False)
    scope: Literal["OWNER_RECORDED_DECLARATION_REVIEWS_ONLY"]
    history_completeness: Literal["UNVERIFIED"]
    historical_authentication_scope: Literal["NOT_ESTABLISHED"]
    current_use_scope: Literal["NOT_ESTABLISHED"]
    source_link_scope: Literal["NOT_ESTABLISHED"]
    document_verification: Literal["NOT_ESTABLISHED"]
    eligibility_scope: Literal["NOT_ESTABLISHED"]
    payment_scope: Literal["NOT_ESTABLISHED"]

    @model_validator(mode="after")
    def consistent_selection(self) -> Self:
        if (self.head_no == "0") != (self.head_id is None):
            raise ValueError("The recorded review head is inconsistent")
        if self.selected is not None:
            selected = self.selected
            assessment = selected.assessment
            if (
                int(selected.review_no) > int(self.head_no)
                or (selected.review_no == self.head_no) != (selected.id == self.head_id)
                or (
                    assessment.event_id,
                    assessment.revision_id,
                    assessment.revision_no,
                    assessment.security_id,
                )
                != (self.event_id, self.revision_id, self.revision_no, self.security_id)
            ):
                raise ValueError("The recorded review selection is inconsistent")
        return self
