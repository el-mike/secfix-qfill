"""SQLite store: questionnaire/question/answer round-trip, counts, status, KB + FTS5."""

import sqlite3

import pytest

from qfill.analyse import StaticLayoutAnalyser
from qfill.policy import AnswerStatus, ReviewReason
from qfill.store import Answer, Counts, NewKbEntry, QuestionnaireStatus, Store
from qfill.xlsx.reader import open_workbook
from qfill.xlsx.spec import build_spec

PIEDPIPER = "templates/empty-questionnaire-piedpiper.xlsx"


@pytest.fixture(scope="module")
def spec(root_dir):
    mapping = StaticLayoutAnalyser.from_file(root_dir / "tests/fixtures/layouts/empty-questionnaire-piedpiper.json")
    return build_spec(open_workbook(root_dir / PIEDPIPER), mapping.mapping)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "sub" / "qfill.db") as s:
        yield s


def _answer(status: AnswerStatus, **kw) -> Answer:
    return Answer(values={"G13": 5, "I13": "Encrypted."}, confidence=0.9, status=status, **kw)


def test_schema_created_on_open(tmp_path):
    path = tmp_path / "qfill.db"
    Store(path).close()
    names = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}
    assert {"kb_documents", "kb_entries", "kb_entries_fts", "questionnaires", "questions", "answers"} <= names
    Store(path).close()  # re-open is a no-op


def test_questionnaire_round_trip(store, spec):
    q = store.create_questionnaire(filename="pp.xlsx", source_path="runs/uploads/1.xlsx", spec=spec, threshold=0.8)
    assert q.status is QuestionnaireStatus.FILLING
    assert q.threshold == 0.8 and q.error is None and q.sha256 == spec.source_sha256
    assert q.counts == Counts(total=12)
    assert store.get_spec(q.id) == spec
    assert [x.id for x in store.list_questionnaires()] == [q.id]

    questions = store.list_questions(q.id)
    assert [s.question for s in questions] == spec.questions
    assert all(s.answer is None for s in questions)

    first = questions[0]
    raw = {"tool_use": {"rating": 5, "text": "Encrypted."}, "usage": {"input_tokens": 10}}
    store.save_answer(first.id, _answer(AnswerStatus.AUTO_APPROVED, rationale="KB", cited_ids=[3, 4], raw_response=raw))
    got = store.get_question(first.id).answer
    assert got.values == {"G13": 5, "I13": "Encrypted."}  # rating stays an int
    assert got.cited_ids == [3, 4] and got.raw_response == raw and got.rationale == "KB"
    assert got.updated_at.endswith("Z")

    # upsert: the reviewer edits the same answer
    store.save_answer(first.id, _answer(AnswerStatus.NEEDS_REVIEW, review_reasons=[ReviewReason.LOW_CONFIDENCE]))
    got = store.get_question(first.id).answer
    assert got.status is AnswerStatus.NEEDS_REVIEW
    assert got.review_reasons == [ReviewReason.LOW_CONFIDENCE]
    assert got.raw_response is None


def test_counts_and_status(store, spec):
    q = store.create_questionnaire(filename="pp.xlsx", source_path="x.xlsx", spec=spec, threshold=0.75)
    ids = [s.id for s in store.list_questions(q.id)]
    statuses = [
        AnswerStatus.AUTO_APPROVED,
        AnswerStatus.APPROVED,
        AnswerStatus.EDITED,
        AnswerStatus.NEEDS_REVIEW,
        AnswerStatus.NEEDS_REVIEW,
        AnswerStatus.PREFILLED,
    ]
    for qid, status in zip(ids, statuses, strict=False):
        store.save_answer(qid, _answer(status))
    assert store.get_questionnaire(q.id).counts == Counts(total=12, answered=6, needs_review=2, approved=3, prefilled=1)

    store.set_questionnaire_status(q.id, QuestionnaireStatus.FAILED, error="interrupted")
    got = store.get_questionnaire(q.id)
    assert got.status is QuestionnaireStatus.FAILED and got.error == "interrupted"
    assert [x.id for x in store.list_questionnaires_by_status(QuestionnaireStatus.FAILED)] == [q.id]

    store.set_questionnaire_status(q.id, QuestionnaireStatus.READY)
    assert store.get_questionnaire(q.id).error is None
    with pytest.raises(KeyError):
        store.set_questionnaire_status(999, QuestionnaireStatus.READY)


def test_list_newest_first_and_missing(store, spec):
    a = store.create_questionnaire(filename="a.xlsx", source_path="a", spec=spec, threshold=0.75)
    b = store.create_questionnaire(filename="b.xlsx", source_path="b", spec=spec, threshold=0.75)
    assert [x.id for x in store.list_questionnaires()] == [b.id, a.id]
    assert store.get_questionnaire(999) is None and store.get_question(999) is None


def test_kb_documents_and_fts(store):
    entries = [
        NewKbEntry(
            question="Data Security / Encryption / Data at rest",
            answer="AES-256 on disks and backups.",
            values={"Rating": 5, "Comments": "AES-256 on disks and backups."},
            source="kb.xlsx!S!I13",
        ),
        NewKbEntry(question="Access / MFA", answer="MFA is enforced for all staff.", source="kb.xlsx!S!I20"),
    ]
    doc = store.add_kb_document("kb.xlsx", "abc", entries)
    assert doc.entries == 2 and doc.filename == "kb.xlsx"
    assert store.kb_document_by_sha("abc") == doc and store.kb_document_by_sha("nope") is None
    assert store.list_kb_documents() == [doc]
    assert store.count_kb_entries() == 2

    hits = store.search_kb('"backups" OR "mfa"')
    assert {h.source for h in hits} == {"kb.xlsx!S!I13", "kb.xlsx!S!I20"}
    assert store.search_kb('"encryption"')[0].values == {"Rating": 5, "Comments": "AES-256 on disks and backups."}
    assert [e.id for e in store.list_kb_entries([hits[0].id])] == [hits[0].id]
    with pytest.raises(sqlite3.IntegrityError):
        store.add_kb_document("copy.xlsx", "abc", [])
