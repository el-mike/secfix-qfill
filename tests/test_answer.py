"""Answer generation with a fake Claude client: schema, prompt, parsing, concurrency, policy mapping."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from xlsx_helpers import PIEDPIPER, SAMPLE, spec_for

from qfill.answer import (
    FALLBACK_BETA,
    SYSTEM_PROMPT,
    AnalyseRequest,
    AnalyseResponse,
    AnswerOutcome,
    ClaudeAnswerer,
    answer_all,
    render_request,
    response_schema,
    to_answer,
)
from qfill.policy import AnswerStatus, ReviewReason
from qfill.store import KbHit

PP_Q = spec_for(PIEDPIPER).questions[0]  # G13 rating + I13 text
SAMPLE_Q = spec_for(SAMPLE).questions[0]  # B5 choice + C5 text (4000)


def hit(id_: int, answer: str = "All data at rest is encrypted with AES-256.") -> KbHit:
    return KbHit(
        id=id_,
        document_id=1,
        question="Data Security / Data Encryption / Data at rest (includes backups)",
        answer=answer,
        values={"Vendor Comments / Notes": answer},
        source=f"kb.xlsx!SaaS Questionnaire!I{12 + id_}",
        score=-3.2,
    )


class FakeMessages:
    def __init__(self, text: str | None, stop_reason: str = "end_turn"):
        self.text, self.stop_reason, self.calls = text, stop_reason, []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        content = (
            [] if self.text is None else [SimpleNamespace(type="text", text=self.text)]
        )
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=content,
            to_dict=lambda: {"stop_reason": self.stop_reason, "text": self.text},
        )


def fake_client(text, stop_reason="end_turn"):
    return SimpleNamespace(
        beta=SimpleNamespace(messages=FakeMessages(text, stop_reason))
    )


def good_json(**overrides) -> str:
    body = {
        "rating": 5,
        "text": "Encrypted with AES-256.",
        "confidence": 0.92,
        "cited_ids": [1],
        "rationale": "Direct match.",
    }
    return json.dumps(body | overrides)


# --- Schema and prompt ----------------------------------------------------------


def test_schema_matches_targets():
    pp = response_schema(PP_Q)
    assert list(pp["properties"]) == [
        "rating",
        "text",
        "confidence",
        "cited_ids",
        "rationale",
    ]
    assert pp["properties"]["rating"]["anyOf"][0] == {
        "type": "integer",
        "enum": [1, 2, 3, 4, 5],
    }
    assert (
        pp["required"] == list(pp["properties"]) and pp["additionalProperties"] is False
    )

    sample = response_schema(SAMPLE_Q)
    assert list(sample["properties"]) == [
        "choice",
        "text",
        "confidence",
        "cited_ids",
        "rationale",
    ]
    assert sample["properties"]["choice"]["anyOf"][0]["enum"] == [
        "In place",
        "Partially in place",
        "Not in place",
        "Not applicable",
    ]


def test_prompt_has_question_fields_labels_and_hits():
    question = PP_Q.model_copy(update={"prefilled_values": {"F13": "5"}})
    text = render_request(AnalyseRequest(question=question, hits=[hit(1), hit(2)]))
    assert "<question>\nData at rest (includes backups)\n</question>" in text
    assert "Context: Category: Data Security; Item: Data Encryption" in text
    assert "Already filled in this row (keep consistent): F13: 5" in text
    assert (
        '1 = "Does not meet Criter"' in text
        and '5 = "Completely meets criteria"' in text
    )
    assert '<entry id="1"' in text and '<entry id="2"' in text
    assert "at most 4000 characters" in render_request(
        AnalyseRequest(question=SAMPLE_Q, hits=[])
    )
    assert "(no matching entries)" in render_request(
        AnalyseRequest(question=SAMPLE_Q, hits=[])
    )


# --- Claude call ----------------------------------------------------------------


def test_request_shape_and_parsed_response():
    client = fake_client(good_json())
    outcome = asyncio.run(
        ClaudeAnswerer(client, "claude-sonnet-5-5").answer(
            AnalyseRequest(question=PP_Q, hits=[hit(1)])
        )
    )
    assert outcome.error is None
    assert outcome.response == AnalyseResponse(
        rating=5,
        text="Encrypted with AES-256.",
        confidence=0.92,
        cited_ids=[1],
        rationale="Direct match.",
    )
    assert outcome.raw_response == {"stop_reason": "end_turn", "text": good_json()}
    (call,) = client.beta.messages.calls
    assert call["model"] == "claude-sonnet-5-5"
    assert call["betas"] == [FALLBACK_BETA] and call["fallbacks"] == "default"
    assert call["system"] == [
        {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
    ]
    assert call["output_config"]["format"] == {
        "type": "json_schema",
        "schema": response_schema(PP_Q),
    }
    assert "tool_choice" not in call


@pytest.mark.parametrize(
    "text, stop_reason, error",
    [
        ("{not json", "end_turn", "invalid model output"),
        (json.dumps({"rating": "high"}), "end_turn", "invalid model output"),
        (None, "refusal", "stop_reason=refusal"),
        (None, "max_tokens", "stop_reason=max_tokens"),
        (None, "end_turn", "no text block"),
    ],
)
def test_unusable_output_becomes_needs_review(text, stop_reason, error):
    request = AnalyseRequest(question=PP_Q, hits=[hit(1)])
    outcome = asyncio.run(
        ClaudeAnswerer(fake_client(text, stop_reason), "m").answer(request)
    )
    assert outcome.response is None and error in outcome.error
    answer = to_answer(request, outcome, threshold=0.75)
    assert answer.status is AnswerStatus.NEEDS_REVIEW
    assert answer.review_reasons == [ReviewReason.MODEL_ERROR]
    assert answer.values == {} and answer.confidence == 0.0


# --- Concurrency ----------------------------------------------------------------


class SlowAnswerer:
    def __init__(self):
        self.in_flight = self.max_in_flight = 0

    async def answer(self, request):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        if request.question.row == 15:
            raise RuntimeError("API down")
        return AnswerOutcome(response=AnalyseResponse(confidence=1.0))


def test_answer_all_limits_concurrency_and_isolates_errors():
    answerer = SlowAnswerer()
    questions = spec_for(PIEDPIPER).questions
    requests = [AnalyseRequest(question=q, hits=[]) for q in questions]
    outcomes = asyncio.run(answer_all(answerer, requests, concurrency=3))
    assert answerer.max_in_flight == 3
    assert len(outcomes) == 12
    failed = next(o for o, q in zip(outcomes, questions, strict=True) if q.row == 15)
    assert failed.response is None and "RuntimeError: API down" in failed.error
    assert sum(o.response is not None for o in outcomes) == 11


# --- Policy mapping -------------------------------------------------------------


def outcome(**fields) -> AnswerOutcome:
    return AnswerOutcome(response=AnalyseResponse(**fields), raw_response={"x": 1})


def test_confident_answer_maps_to_cells():
    request = AnalyseRequest(question=PP_Q, hits=[hit(1)])
    answer = to_answer(
        request,
        outcome(rating=4, text="Yes.", confidence=0.9, cited_ids=[1], rationale="r"),
        0.75,
    )
    assert answer.status is AnswerStatus.AUTO_APPROVED
    assert answer.values == {"G13": 4, "I13": "Yes."}
    assert answer.cited_ids == [1] and answer.raw_response == {"x": 1}


def test_low_confidence_and_unknown_citations():
    request = AnalyseRequest(question=PP_Q, hits=[hit(1)])
    answer = to_answer(
        request, outcome(rating=4, text="Yes.", confidence=0.5, cited_ids=[7, 7]), 0.75
    )
    assert answer.status is AnswerStatus.NEEDS_REVIEW
    assert answer.review_reasons == [
        ReviewReason.LOW_CONFIDENCE,
        ReviewReason.NO_CITATION,
    ]
    assert answer.cited_ids == []  # id 7 was never shown to the model


def test_no_evidence_leaves_cells_empty():
    request = AnalyseRequest(question=SAMPLE_Q, hits=[])
    answer = to_answer(request, outcome(choice=None, text=None, confidence=0.4), 0.75)
    assert answer.review_reasons == [ReviewReason.NO_EVIDENCE]
    assert answer.values == {} and answer.confidence == 0.0
