from dataclasses import dataclass, field

import pytest

from qfill.policy import AnswerStatus, ReviewReason, review
from qfill.xlsx.models import Question, Target, TargetKind

R = ReviewReason
OPTIONS = ["Yes", "No", "N/A", "Partially"]

PIED_PIPER = Question(  # rating + text
    id="q1",
    sheet="SaaS Questionnaire",
    row=13,
    text="Data at rest (includes backups)",
    targets=[
        Target(cell="G13", kind=TargetKind.RATING, options=["1", "2", "3", "4", "5"]),
        Target(cell="I13", kind=TargetKind.TEXT),
    ],
)
SAMPLE = Question(  # choice + text with max_len
    id="q2",
    sheet="access control",
    row=5,
    text="Is MFA enforced?",
    targets=[
        Target(cell="B5", kind=TargetKind.CHOICE, options=OPTIONS),
        Target(cell="C5", kind=TargetKind.TEXT, max_len=10),
    ],
)
TEXT_ONLY = Question(id="q3", sheet="s", row=2, text="Describe.", targets=[Target(cell="C2", kind=TargetKind.TEXT)])


@dataclass
class Resp:
    choice: str | None = None
    rating: int | None = None
    text: str | None = None
    confidence: float = 0.9
    cited_ids: list[int] = field(default_factory=lambda: [1])


CASES = [
    # id, question, response, expected reasons
    ("auto_approved_rating", PIED_PIPER, Resp(rating=5, text="Encrypted."), []),
    ("auto_approved_choice", SAMPLE, Resp(choice="Yes", text="MFA on."), []),
    ("at_threshold_ok", SAMPLE, Resp(choice="No", text="x", confidence=0.75), []),
    ("text_exactly_max_len", SAMPLE, Resp(choice="Yes", text="a" * 10), []),
    ("low_confidence", PIED_PIPER, Resp(rating=4, text="x", confidence=0.74), [R.LOW_CONFIDENCE]),
    ("no_citation", PIED_PIPER, Resp(rating=4, text="x", cited_ids=[]), [R.NO_CITATION]),
    ("invalid_choice", SAMPLE, Resp(choice="yes", text="x"), [R.INVALID_CHOICE]),
    ("missing_choice", SAMPLE, Resp(text="x"), [R.INVALID_CHOICE]),
    ("rating_too_high", PIED_PIPER, Resp(rating=6, text="x"), [R.INVALID_RATING]),
    ("rating_zero", PIED_PIPER, Resp(rating=0, text="x"), [R.INVALID_RATING]),
    ("rating_bool", PIED_PIPER, Resp(rating=True, text="x"), [R.INVALID_RATING]),
    ("rating_str", PIED_PIPER, Resp(rating="5", text="x"), [R.INVALID_RATING]),
    ("missing_rating", PIED_PIPER, Resp(text="x"), [R.INVALID_RATING]),
    ("too_long", SAMPLE, Resp(choice="Yes", text="a" * 11), [R.TOO_LONG]),
    ("too_long_excel_cap", TEXT_ONLY, Resp(text="a" * 32_768), [R.TOO_LONG]),
    (
        "combined",
        SAMPLE,
        Resp(choice="Maybe", text="a" * 11, confidence=0.2, cited_ids=[]),
        [R.LOW_CONFIDENCE, R.NO_CITATION, R.INVALID_CHOICE, R.TOO_LONG],
    ),
]


@pytest.mark.parametrize(("question", "resp", "expected"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_review_reasons(question, resp, expected):
    result = review(resp, question, threshold=0.75)
    assert result.reasons == expected
    assert result.status == (AnswerStatus.NEEDS_REVIEW if expected else AnswerStatus.AUTO_APPROVED)
    assert result.confidence == resp.confidence


@pytest.mark.parametrize(
    ("question", "resp"),
    [
        (PIED_PIPER, Resp(confidence=0.95)),
        (SAMPLE, Resp(choice="", text="   ", confidence=0.95, cited_ids=[])),
        (TEXT_ONLY, Resp(text=None, confidence=0.5)),
    ],
    ids=["all_none", "blank_strings", "text_only"],
)
def test_no_evidence_forces_zero_confidence(question, resp):
    result = review(resp, question, threshold=0.75)
    assert result.status == AnswerStatus.NEEDS_REVIEW
    assert result.reasons == [R.NO_EVIDENCE]
    assert result.confidence == 0.0


def test_values_for_absent_kinds_are_ignored():
    # PIED_PIPER has no choice target, so a stray choice is neither evidence nor invalid.
    assert review(Resp(choice="junk"), PIED_PIPER, 0.75).reasons == [R.NO_EVIDENCE]
    assert review(Resp(choice="junk", rating=3, text="x"), PIED_PIPER, 0.75).reasons == []


def test_reasons_serialize_as_contract_strings():
    result = review(Resp(choice="Maybe", text="x", cited_ids=[]), SAMPLE, 0.75)
    assert [str(r) for r in result.reasons] == ["no_citation", "invalid_choice"]
    assert str(result.status) == "needs_review"
