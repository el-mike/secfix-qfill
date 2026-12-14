"""KB ingest (idempotent), FTS5 query builder and search ranking."""

import asyncio
import json
import shutil

import pytest

from qfill.analyse import StaticLayoutAnalyser
from qfill.cli import main
from qfill.kb.ingest import KbLayoutError, ingest
from qfill.kb.search import build_match_query, search
from qfill.store import Store
from qfill.xlsx.models import LayoutMapping

KB_FILE = "completed-questionnaire-piedpiper-v4.xlsx"
LAYOUTS = "tests/fixtures/layouts"


@pytest.fixture(scope="module")
def analyser(root_dir):
    return StaticLayoutAnalyser.from_file(root_dir / LAYOUTS / KB_FILE.replace(".xlsx", ".json"))


@pytest.fixture(scope="module")
def kb_store(kb_dir, analyser):
    with Store(":memory:") as store:
        asyncio.run(ingest(store, kb_dir, analyser))
        yield store


def test_ingest_is_idempotent(tmp_path, kb_dir, analyser):
    with Store(tmp_path / "qfill.db") as store:
        first = asyncio.run(ingest(store, kb_dir, analyser))
        assert first.model_dump() == {"ingested": [KB_FILE], "skipped": [], "entries_total": 12}
        second = asyncio.run(ingest(store, kb_dir, analyser))
        assert second.model_dump() == {"ingested": [], "skipped": [KB_FILE], "entries_total": 12}
        assert [d.entries for d in store.list_kb_documents()] == [12]


def test_entries_have_context_answer_and_source(kb_store):
    entries = kb_store.list_kb_entries()
    assert len(entries) == 12
    for e in entries:
        assert " / " in e.question  # context + question
        assert e.answer.strip()
        assert e.source.startswith(f"{KB_FILE}!SaaS Questionnaire!I")
        ratings = [v for v in e.values.values() if isinstance(v, int)]
        assert len(ratings) == 1  # the rating column keeps its numeric value


@pytest.mark.parametrize(
    "question",
    [
        "Data at rest (includes backups)",
        "Encryption in transit / at rest?",
        "Is the vendor's data > 1 year 'retained'?",
        'Access "control" AND (NOT mfa) OR NEAR* -backups ^col:x',
    ],
)
def test_query_builder_handles_fts_syntax(kb_store, question):
    match = build_match_query(question)
    assert match and all(part.startswith('"') and part.endswith('"') for part in match.split(" OR "))
    assert search(kb_store, question)  # no sqlite3.OperationalError, and some hit


def test_query_builder_drops_noise():
    assert build_match_query("Is it at the / ( ' > ?") is None
    assert build_match_query("Backups, backups and BACKUPS") == '"backups"'


def test_empty_query_returns_no_hits(kb_store):
    assert search(kb_store, "?? / ()") == []


def test_data_at_rest_ranks_first(kb_store):
    hits = search(kb_store, "Data at rest (includes backups)", k=5)
    assert hits[0].question.endswith("Data at rest (includes backups)")
    assert hits[0].score < hits[1].score


def test_bad_mapping_raises_with_filename(tmp_path, kb_dir):
    shutil.copy(kb_dir / KB_FILE, tmp_path / KB_FILE)
    bad = StaticLayoutAnalyser(
        LayoutMapping.model_validate(
            {
                "sheets": [
                    {
                        "sheet": "Nope",
                        "is_questionnaire": True,
                        "note": "x",
                        "header_row": 1,
                        "question_column": "A",
                        "answer_columns": [{"column": "B", "kind": "text"}],
                    }
                ]
            }
        )
    )
    with Store(":memory:") as store:
        with pytest.raises(KbLayoutError) as exc:
            asyncio.run(ingest(store, tmp_path, bad))
        assert exc.value.filename == KB_FILE and exc.value.problems
        assert store.count_kb_entries() == 0


def test_cli_ingest(tmp_path, root_dir, monkeypatch, capsys):
    monkeypatch.setenv("QFILL_DATA_DIR", str(tmp_path))
    args = ["ingest", str(root_dir / "kb"), "--layouts", str(root_dir / LAYOUTS)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["entries_total"] == 12
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"ingested": [], "skipped": [KB_FILE], "entries_total": 12}
    assert (tmp_path / "qfill.db").exists()
