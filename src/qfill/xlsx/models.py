"""Data models for the analyse step: the LLM layout mapping and the deterministic spec built from it."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, computed_field

# --- Layout mapping: what the LLM decides from the workbook profile --------------------


class AnswerColumn(BaseModel):
    column: str = Field(description="Column letter, e.g. 'G'.")
    kind: Literal["text", "choice", "rating"] = Field(
        description="text = free text; choice = one of a fixed option list (dropdown); "
        "rating = an integer on a numeric scale."
    )
    scale_min: int | None = Field(
        default=None, description="Rating only: lowest value."
    )
    scale_max: int | None = Field(
        default=None, description="Rating only: highest value."
    )
    scale_key_range: str | None = Field(
        default=None,
        description="Rating only: range of a key/legend in the workbook that defines the scale, "
        "two columns wide (value, label), e.g. \"'Formulae'!K3:L7\". Null if there is none.",
    )


class IgnoredColumn(BaseModel):
    column: str
    reason: Literal["follow_up", "attachment", "requester_owned", "computed", "other"]
    note: str = Field(description="One short sentence: why this column is not filled.")


class SheetLayout(BaseModel):
    sheet: str = Field(description="Exact sheet name.")
    is_questionnaire: bool = Field(
        description="True if the sheet holds questions the responder must answer."
    )
    note: str = Field(description="One short sentence explaining the decision.")
    header_row: int | None = Field(
        default=None,
        description="Row number of the table header; null if not a questionnaire.",
    )
    question_column: str | None = Field(
        default=None, description="Column letter holding the question text."
    )
    context_columns: list[str] = Field(
        default=[],
        description="Columns that group or qualify questions (e.g. a category or section label).",
    )
    answer_columns: list[AnswerColumn] = Field(
        default=[], description="Columns the responder must fill for each question."
    )
    ignored_columns: list[IgnoredColumn] = Field(
        default=[], description="Header columns of the table that must NOT be filled."
    )


class LayoutMapping(BaseModel):
    sheets: list[SheetLayout]


# --- Spec: deterministic result of applying a mapping to the workbook -------------------


class TargetKind(StrEnum):
    TEXT = "text"
    CHOICE = "choice"
    RATING = "rating"


class ColumnRole(StrEnum):
    QUESTION = "question"
    CONTEXT = "context"
    CHOICE = "choice"
    RATING = "rating"
    TEXT = "text"


class SkipReason(StrEnum):
    # decided by the layout analysis
    FOLLOW_UP = "follow_up"
    ATTACHMENT = "attachment"
    REQUESTER_OWNED = "requester_owned"
    COMPUTED = "computed"
    OTHER = "other"
    # enforced by code
    HIDDEN = "hidden"
    HAS_VALUE = "has_value"
    FORMULA = "formula"


class Target(BaseModel):
    cell: str
    kind: TargetKind
    options: list[str] | None = None
    labels: dict[str, str] | None = None
    max_len: int | None = None


class Question(BaseModel):
    id: str
    sheet: str
    row: int
    text: str
    context: dict[str, str] = {}
    targets: list[Target]
    # Answer cells already filled in the upload (cell -> text): kept as-is, given to the LLM as context.
    prefilled_values: dict[str, str] = {}

    @computed_field
    @property
    def prefilled(self) -> bool:
        """Every answer cell already has content: nothing to fill, never sent to the LLM."""
        return not self.targets


class Column(BaseModel):
    letter: str
    header: str
    role: ColumnRole


class SheetSpec(BaseModel):
    name: str
    part_path: str
    header_row: int
    columns: list[Column]


class Skipped(BaseModel):
    sheet: str
    ref: str  # column letter ("E") or cell ("B5")
    reason: SkipReason
    note: str | None = None


class QuestionnaireSpec(BaseModel):
    source_sha256: str
    sheets: list[SheetSpec]
    questions: list[Question]
    skipped: list[Skipped] = []
