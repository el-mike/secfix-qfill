"""Wire types of the JSON API, as defined in docs/api-contract.md."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

QuestionnaireStatus = Literal["filling", "in_review", "ready", "failed"]
AnswerStatus = Literal["auto_approved", "needs_review", "approved", "edited", "prefilled"]
ReviewReason = Literal[
    "low_confidence", "no_citation", "no_evidence", "invalid_choice", "invalid_rating", "too_long"
]
TargetKind = Literal["text", "choice", "rating"]
CellValue = int | str


class Counts(BaseModel):
    total: int
    answered: int
    needs_review: int
    approved: int  # approved + edited + auto_approved
    prefilled: int = 0


class QuestionnaireSummary(BaseModel):
    id: int
    filename: str
    status: QuestionnaireStatus
    created_at: datetime
    confidence_threshold: float
    counts: Counts
    error: str | None = None


class TargetView(BaseModel):
    cell: str
    kind: TargetKind
    options: list[str] | None = None
    labels: dict[str, str] | None = None
    max_len: int | None = None


class Citation(BaseModel):
    id: int
    question: str
    answer: str
    source: str


class AnswerView(BaseModel):
    values: dict[str, CellValue]
    confidence: float
    rationale: str
    status: AnswerStatus
    review_reasons: list[ReviewReason]
    citations: list[Citation]
    updated_at: datetime


class QuestionView(BaseModel):
    id: int
    key: str
    sheet: str
    row: int
    text: str
    context: dict[str, str]
    targets: list[TargetView]
    answer: AnswerView | None = None
    # answer cells already filled in the upload: kept as-is, used as LLM context
    prefilled_values: dict[str, CellValue] = {}


class QuestionnaireDetail(QuestionnaireSummary):
    questions: list[QuestionView]


class QuestionnaireList(BaseModel):
    items: list[QuestionnaireSummary]


class ApproveBody(BaseModel):
    action: Literal["approve"]


class EditBody(BaseModel):
    action: Literal["edit"]
    values: dict[str, CellValue]


ReviewBody = Annotated[ApproveBody | EditBody, Field(discriminator="action")]


class ReviewResult(BaseModel):
    question: QuestionView
    questionnaire: QuestionnaireSummary


class KbDocument(BaseModel):
    id: int
    filename: str
    sha256: str
    entries: int
    ingested_at: datetime


class KbList(BaseModel):
    documents: list[KbDocument]


class IngestResult(BaseModel):
    ingested: list[str]
    skipped: list[str]
    entries_total: int


class Download(BaseModel):
    """A filled workbook ready to serve."""

    filename: str
    content: bytes
    changed_parts: list[str]
