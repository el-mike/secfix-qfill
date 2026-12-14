"""Fill pipeline end to end with a fake answerer: upload -> fill -> review -> export (+ CLI)."""

import asyncio
import io
from types import SimpleNamespace

import openpyxl
import pytest
from xlsx_helpers import LAYOUTS, PIEDPIPER, ROOT, SAMPLE

from qfill import answer as answer_module
from qfill.analyse import StaticLayoutAnalyser
from qfill.answer import AnalyseResponse, AnswerOutcome
from qfill.cli import main
from qfill.config import Settings
from qfill.kb.ingest import ingest
from qfill.pipeline import PendingReview, Pipeline
from qfill.policy import AnswerStatus, ReviewReason
from qfill.store import Answer, QuestionnaireStatus, Store
from qfill.xlsx.models import TargetKind

KB_LAYOUT = LAYOUTS / "completed-questionnaire-piedpiper-v4.json"
PP_LAYOUT = LAYOUTS / "empty-questionnaire-piedpiper.json"


class KbEchoAnswerer:
    """Deterministic stand-in for Claude: answers from the top KB hit; `doubtful` rows get 0.4."""

    def __init__(self, doubtful_rows=()):
        self.doubtful_rows = set(doubtful_rows)
        self.calls = []

    async def answer(self, request):
        q = request.question
        self.calls.append(q.id)
        if not request.hits:
            return AnswerOutcome(response=AnalyseResponse(confidence=0.0))
        top = request.hits[0]
        fields = {}
        for t in q.targets:
            if t.kind is TargetKind.TEXT:
                fields["text"] = top.answer
            elif t.kind is TargetKind.RATING:
                fields["rating"] = 4
            else:
                fields["choice"] = t.options[0]
        confidence = 0.4 if q.row in self.doubtful_rows else 0.9
        return AnswerOutcome(
            response=AnalyseResponse(
                **fields, confidence=confidence, cited_ids=[top.id], rationale="top hit"
            ),
            raw_response={"fake": True},
        )


@pytest.fixture
def env(tmp_path):
    settings = Settings(data_dir=tmp_path / "runs", llm_concurrency=2)
    store = Store(settings.data_dir / "qfill.db")
    asyncio.run(ingest(store, ROOT / "kb", StaticLayoutAnalyser.from_file(KB_LAYOUT)))
    yield settings, store
    store.close()


def make_pipeline(env, answerer, layout=PP_LAYOUT):
    settings, store = env
    return Pipeline(store, settings, StaticLayoutAnalyser.from_file(layout), answerer)


def test_fill_piedpiper_end_to_end(env):
    pipeline = make_pipeline(env, KbEchoAnswerer())
    created = asyncio.run(
        pipeline.create_questionnaire("pp.xlsx", PIEDPIPER.read_bytes())
    )
    assert created.status is QuestionnaireStatus.FILLING
    assert created.counts.total == 12 and created.counts.answered == 0
    assert created.source_path.endswith(f"{created.sha256}.xlsx")

    filled = asyncio.run(pipeline.run_fill(created.id))
    assert filled.status is QuestionnaireStatus.READY
    assert filled.counts.approved == 12 and filled.counts.needs_review == 0

    export = pipeline.export(created.id)
    assert export.filename == "pp-filled.xlsx"
    assert export.report.ok
    assert export.report.changed_parts == [
        "xl/worksheets/sheet2.xml",
        "xl/workbook.xml",
    ]
    ws = openpyxl.load_workbook(io.BytesIO(export.data))["SaaS Questionnaire"]
    assert ws["G13"].value == 4
    assert ws["I13"].value.startswith(
        "All data at rest"
    )  # the KB answer for the same question
    assert ws["I20"].value  # the cell that had no <c> element


def test_review_cycle_keeps_human_answers(env):
    answerer = KbEchoAnswerer(doubtful_rows={14, 15})
    pipeline = make_pipeline(env, answerer)
    q = asyncio.run(pipeline.create_questionnaire("pp.xlsx", PIEDPIPER.read_bytes()))
    filled = asyncio.run(pipeline.run_fill(q.id))
    assert filled.status is QuestionnaireStatus.IN_REVIEW
    assert filled.counts.needs_review == 2

    by_row = {s.question.row: s for s in pipeline.store.list_questions(q.id)}
    with pytest.raises(PendingReview) as exc:
        pipeline.export(q.id)
    assert sorted(exc.value.question_ids) == sorted([by_row[14].id, by_row[15].id])
    assert by_row[14].answer.review_reasons == [ReviewReason.LOW_CONFIDENCE]

    # A human edits row 14; row 15 stays pending and is re-answered by the next run.
    edited = Answer(
        values={"G14": 3, "I14": "Edited by a human."},
        confidence=0.4,
        status=AnswerStatus.EDITED,
    )
    pipeline.store.save_answer(by_row[14].id, edited)
    answerer.doubtful_rows.clear()
    answerer.calls.clear()
    refilled = asyncio.run(pipeline.run_fill(q.id))
    assert answerer.calls == ["SaaS Questionnaire!15"]
    assert refilled.status is QuestionnaireStatus.READY

    ws = openpyxl.load_workbook(io.BytesIO(pipeline.export(q.id).data))[
        "SaaS Questionnaire"
    ]
    assert (ws["G14"].value, ws["I14"].value) == (3, "Edited by a human.")


def test_no_kb_hits_means_no_evidence(tmp_path):
    settings = Settings(data_dir=tmp_path / "runs")
    with Store(settings.data_dir / "qfill.db") as store:  # empty KB
        pipeline = Pipeline(
            store,
            settings,
            StaticLayoutAnalyser.from_file(LAYOUTS / f"{SAMPLE.stem}.json"),
            KbEchoAnswerer(),
        )
        q = asyncio.run(pipeline.create_questionnaire("s.xlsx", SAMPLE.read_bytes()))
        filled = asyncio.run(pipeline.run_fill(q.id))
        assert filled.counts.needs_review == 10
        reasons = {tuple(s.answer.review_reasons) for s in store.list_questions(q.id)}
        assert reasons == {(ReviewReason.NO_EVIDENCE,)}


def test_prefilled_questionnaire_needs_no_calls(env):
    answerer = KbEchoAnswerer()
    pipeline = make_pipeline(env, answerer, layout=KB_LAYOUT)
    kb_file = ROOT / "kb/completed-questionnaire-piedpiper-v4.xlsx"
    q = asyncio.run(pipeline.create_questionnaire("done.xlsx", kb_file.read_bytes()))
    assert q.counts.prefilled == 12
    filled = asyncio.run(pipeline.run_fill(q.id))
    assert answerer.calls == []
    assert filled.status is QuestionnaireStatus.READY
    export = pipeline.export(q.id)
    assert export.report.ok and export.report.changed_cells == []


def test_fill_failure_marks_questionnaire_failed(env, monkeypatch):
    pipeline = make_pipeline(env, KbEchoAnswerer())
    q = asyncio.run(pipeline.create_questionnaire("pp.xlsx", PIEDPIPER.read_bytes()))

    def broken_search(*args, **kwargs):
        raise RuntimeError("index corrupt")

    monkeypatch.setattr("qfill.pipeline.search", broken_search)
    with pytest.raises(RuntimeError):
        asyncio.run(pipeline.run_fill(q.id))
    failed = pipeline.store.get_questionnaire(q.id)
    assert failed.status is QuestionnaireStatus.FAILED
    assert failed.error == "RuntimeError: index corrupt"


# --- CLI ------------------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """CLI with QFILL_DATA_DIR in tmp and the fake answerer; `doubtful` rows get low confidence."""
    env = SimpleNamespace(path=tmp_path, doubtful=set())
    monkeypatch.setenv("QFILL_DATA_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(
        answer_module, "default_answerer", lambda settings: KbEchoAnswerer(env.doubtful)
    )
    return env


def test_cli_fill_requires_kb(cli_env, capsys):
    out = cli_env.path / "out.xlsx"
    assert (
        main(["fill", str(PIEDPIPER), "-o", str(out), "--layout", str(PP_LAYOUT)]) == 1
    )
    assert "KB is empty" in capsys.readouterr().err
    assert not out.exists()


def test_cli_fill_writes_verified_file(cli_env, capsys):
    assert main(["ingest", str(ROOT / "kb"), "--layouts", str(LAYOUTS)]) == 0
    out = cli_env.path / "out.xlsx"
    assert (
        main(["fill", str(PIEDPIPER), "-o", str(out), "--layout", str(PP_LAYOUT)]) == 0
    )
    assert "wrote" in capsys.readouterr().err
    assert openpyxl.load_workbook(out)["SaaS Questionnaire"]["G13"].value == 4


def test_cli_fill_with_pending_reviews_writes_nothing(cli_env, capsys):
    assert main(["ingest", str(ROOT / "kb"), "--layouts", str(LAYOUTS)]) == 0
    cli_env.doubtful = {16}
    out = cli_env.path / "out.xlsx"
    assert (
        main(["fill", str(PIEDPIPER), "-o", str(out), "--layout", str(PP_LAYOUT)]) == 1
    )
    err = capsys.readouterr().err
    assert (
        "need review" in err
        and "SaaS Questionnaire!16" in err
        and "low_confidence" in err
    )
    assert not out.exists()
