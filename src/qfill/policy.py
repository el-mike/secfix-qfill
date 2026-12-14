"""Deterministic confidence/review policy (D9): decides if an LLM answer needs a human."""

from enum import StrEnum
from typing import NamedTuple, Protocol

from qfill.xlsx.models import Question, TargetKind

EXCEL_CELL_MAX_LEN = 32_767
RATING_MIN, RATING_MAX = 1, 5


class AnswerStatus(StrEnum):
    AUTO_APPROVED = "auto_approved"
    NEEDS_REVIEW = "needs_review"
    # set by a human reviewer or by parsing, never by review()
    APPROVED = "approved"
    EDITED = "edited"
    PREFILLED = "prefilled"


class ReviewReason(StrEnum):
    LOW_CONFIDENCE = "low_confidence"
    NO_CITATION = "no_citation"
    NO_EVIDENCE = "no_evidence"
    INVALID_CHOICE = "invalid_choice"
    INVALID_RATING = "invalid_rating"
    TOO_LONG = "too_long"
    MODEL_ERROR = "model_error"  # the model's output could not be used (refusal, invalid JSON, API error)


class PolicyInput(Protocol):
    """The fields of the LLM tool output the policy reads (T11's `AnalyseResponse` matches it)."""

    choice: str | None
    rating: int | None
    text: str | None
    confidence: float
    cited_ids: list[int]


class Review(NamedTuple):
    status: AnswerStatus
    reasons: list[ReviewReason]
    confidence: float  # the model's confidence, or 0 when there is no evidence


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def review(response: PolicyInput, question: Question, threshold: float) -> Review:
    values = {
        TargetKind.CHOICE: response.choice,
        TargetKind.RATING: response.rating,
        TargetKind.TEXT: response.text,
    }
    kinds = {t.kind for t in question.targets}

    # D9: the model left every value empty -> no evidence; other checks are moot.
    if all(_is_empty(values[k]) for k in kinds):
        return Review(AnswerStatus.NEEDS_REVIEW, [ReviewReason.NO_EVIDENCE], 0.0)

    reasons: set[ReviewReason] = set()
    if response.confidence < threshold:
        reasons.add(ReviewReason.LOW_CONFIDENCE)
    if not response.cited_ids:
        reasons.add(ReviewReason.NO_CITATION)

    for target in question.targets:
        value = values[target.kind]
        if target.kind is TargetKind.CHOICE:
            if value not in (target.options or []):
                reasons.add(ReviewReason.INVALID_CHOICE)
        elif target.kind is TargetKind.RATING:
            if not (isinstance(value, int) and not isinstance(value, bool) and RATING_MIN <= value <= RATING_MAX):
                reasons.add(ReviewReason.INVALID_RATING)
        elif isinstance(value, str):
            limit = min(target.max_len or EXCEL_CELL_MAX_LEN, EXCEL_CELL_MAX_LEN)
            if len(value) > limit:
                reasons.add(ReviewReason.TOO_LONG)

    ordered = [r for r in ReviewReason if r in reasons]
    status = AnswerStatus.NEEDS_REVIEW if ordered else AnswerStatus.AUTO_APPROVED
    return Review(status, ordered, response.confidence)
