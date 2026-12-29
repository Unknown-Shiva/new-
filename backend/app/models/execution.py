"""Staff-only evidence and resolution verification records."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ReviewDecision = Literal["approved", "changes_requested"]
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MAX_EVIDENCE_FILES = 10


class EvidenceItem(BaseModel):
    evidence_id: UUID
    filename: str
    media_type: str
    byte_count: int
    uploaded_at: datetime


class ResolutionReview(BaseModel):
    review_id: UUID
    submitted_by: str
    resolution_summary: str
    evidence_ids: list[UUID]
    submitted_at: datetime
    complaint_updated_at: datetime
    decision: ReviewDecision | None
    reviewed_by: str | None
    remarks: str | None
    reviewed_at: datetime | None


class ExecutionWorkspace(BaseModel):
    available: bool
    evidence: list[EvidenceItem] = Field(default_factory=list)
    latest_review: ResolutionReview | None = None


class PendingReviewItem(BaseModel):
    complaint_id: str
    submitted_at: datetime


class PendingReviewPage(BaseModel):
    available: bool
    items: list[PendingReviewItem] = Field(default_factory=list)
    next_after: int | None = None


class SubmitResolutionReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    resolution_summary: str = Field(min_length=5, max_length=3000)


class DecideResolutionReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: ReviewDecision
    remarks: str = Field(min_length=3, max_length=1500)
