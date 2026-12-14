"""SQLite store: KB documents/entries (+ FTS5), questionnaires, questions and answers.

The schema is created on open. There are no migrations: delete the DB file after a schema change.
"""

import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel

from qfill.policy import AnswerStatus, ReviewReason
from qfill.xlsx.models import Question, QuestionnaireSpec

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    id          INTEGER PRIMARY KEY,
    filename    TEXT NOT NULL,
    sha256      TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_entries (
    id          INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
    question    TEXT NOT NULL,   -- context and question, joined with " / "
    answer      TEXT NOT NULL,
    "values"    TEXT NOT NULL,   -- JSON {column header: value} of every filled answer cell
    source      TEXT NOT NULL    -- "<file>!<sheet>!<cell>"
);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_entries_fts USING fts5(
    question, answer, content='kb_entries', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS kb_entries_ai AFTER INSERT ON kb_entries BEGIN
    INSERT INTO kb_entries_fts(rowid, question, answer) VALUES (new.id, new.question, new.answer);
END;
CREATE TRIGGER IF NOT EXISTS kb_entries_ad AFTER DELETE ON kb_entries BEGIN
    INSERT INTO kb_entries_fts(kb_entries_fts, rowid, question, answer)
    VALUES ('delete', old.id, old.question, old.answer);
END;

CREATE TABLE IF NOT EXISTS questionnaires (
    id          INTEGER PRIMARY KEY,
    filename    TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    source_path TEXT NOT NULL,   -- the uploaded file, kept for write + verify
    spec        TEXT NOT NULL,   -- QuestionnaireSpec JSON
    threshold   REAL NOT NULL,   -- confidence threshold snapshot taken at creation
    status      TEXT NOT NULL,
    error       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
    id               INTEGER PRIMARY KEY,
    questionnaire_id INTEGER NOT NULL REFERENCES questionnaires(id) ON DELETE CASCADE,
    key              TEXT NOT NULL,   -- "<sheet>!<row>"
    data             TEXT NOT NULL,   -- Question JSON
    UNIQUE (questionnaire_id, key)
);
CREATE TABLE IF NOT EXISTS answers (
    question_id    INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    "values"       TEXT NOT NULL,     -- JSON {cell: value}
    confidence     REAL NOT NULL,
    rationale      TEXT,
    status         TEXT NOT NULL,
    review_reasons TEXT NOT NULL,     -- JSON [reason]
    cited_ids      TEXT NOT NULL,     -- JSON [kb_entries.id]
    raw_response   TEXT,              -- JSON of the raw LLM response
    updated_at     TEXT NOT NULL
);
"""


class QuestionnaireStatus(StrEnum):
    FILLING = "filling"
    IN_REVIEW = "in_review"
    READY = "ready"
    FAILED = "failed"


class KbDocument(BaseModel):
    id: int
    filename: str
    sha256: str
    entries: int
    ingested_at: str


class NewKbEntry(BaseModel):
    question: str
    answer: str
    values: dict[str, int | float | str] = {}
    source: str


class KbEntry(NewKbEntry):
    id: int
    document_id: int


class KbHit(KbEntry):
    score: float  # bm25: lower is better


class Counts(BaseModel):
    total: int = 0
    answered: int = 0
    needs_review: int = 0
    approved: int = 0  # approved + edited + auto_approved
    prefilled: int = 0


class Questionnaire(BaseModel):
    id: int
    filename: str
    sha256: str
    source_path: str
    threshold: float
    status: QuestionnaireStatus
    error: str | None
    created_at: str
    updated_at: str
    counts: Counts


class Answer(BaseModel):
    values: dict[str, int | str]
    confidence: float
    rationale: str | None = None
    status: AnswerStatus
    review_reasons: list[ReviewReason] = []
    cited_ids: list[int] = []
    raw_response: dict[str, Any] | None = None
    updated_at: str | None = None  # set by the store on save


class StoredQuestion(BaseModel):
    id: int
    questionnaire_id: int
    question: Question
    answer: Answer | None


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # One connection shared by the web worker threads, serialised by a lock.
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            if str(path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._conn:
            yield self._conn

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # --- KB --------------------------------------------------------------------------

    def kb_document_by_sha(self, sha256: str) -> KbDocument | None:
        rows = self._query(_KB_DOCS_SQL + " WHERE d.sha256 = ? GROUP BY d.id", (sha256,))
        return KbDocument(**rows[0]) if rows else None

    def add_kb_document(self, filename: str, sha256: str, entries: list[NewKbEntry]) -> KbDocument:
        with self._tx() as c:
            doc_id = c.execute(
                "INSERT INTO kb_documents (filename, sha256, ingested_at) VALUES (?, ?, ?)",
                (filename, sha256, _now()),
            ).lastrowid
            c.executemany(
                'INSERT INTO kb_entries (document_id, question, answer, "values", source) VALUES (?, ?, ?, ?, ?)',
                [(doc_id, e.question, e.answer, json.dumps(e.values), e.source) for e in entries],
            )
        doc = self.kb_document_by_sha(sha256)
        assert doc is not None
        return doc

    def list_kb_documents(self) -> list[KbDocument]:
        return [KbDocument(**r) for r in self._query(_KB_DOCS_SQL + " GROUP BY d.id ORDER BY d.id")]

    def count_kb_entries(self) -> int:
        return self._query("SELECT count(*) FROM kb_entries")[0][0]

    def list_kb_entries(self, ids: Sequence[int] | None = None) -> list[KbEntry]:
        sql, params = "SELECT * FROM kb_entries", ()
        if ids is not None:
            sql += f" WHERE id IN ({','.join('?' * len(ids))})"
            params = tuple(ids)
        return [_kb_entry(r) for r in self._query(sql + " ORDER BY id", params)]

    def search_kb(self, match: str, k: int = 5) -> list[KbHit]:
        """Run a raw FTS5 MATCH expression; question matches weigh twice the answer's."""
        rows = self._query(
            "SELECT e.*, bm25(kb_entries_fts, 2.0, 1.0) AS score FROM kb_entries_fts"
            " JOIN kb_entries e ON e.id = kb_entries_fts.rowid"
            " WHERE kb_entries_fts MATCH ? ORDER BY score, e.id LIMIT ?",
            (match, k),
        )
        return [KbHit(**_kb_entry(r).model_dump(), score=r["score"]) for r in rows]

    # --- Questionnaires ----------------------------------------------------------------

    def create_questionnaire(
        self, *, filename: str, source_path: str | Path, spec: QuestionnaireSpec, threshold: float
    ) -> Questionnaire:
        now = _now()
        with self._tx() as c:
            qid = c.execute(
                "INSERT INTO questionnaires (filename, sha256, source_path, spec, threshold, status, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    filename,
                    spec.source_sha256,
                    str(source_path),
                    spec.model_dump_json(),
                    threshold,
                    QuestionnaireStatus.FILLING,
                    now,
                    now,
                ),
            ).lastrowid
            c.executemany(
                "INSERT INTO questions (questionnaire_id, key, data) VALUES (?, ?, ?)",
                [(qid, q.id, q.model_dump_json()) for q in spec.questions],
            )
        result = self.get_questionnaire(qid)
        assert result is not None
        return result

    def get_questionnaire(self, questionnaire_id: int) -> Questionnaire | None:
        rows = self._query("SELECT * FROM questionnaires WHERE id = ?", (questionnaire_id,))
        return self._questionnaire(rows[0]) if rows else None

    def list_questionnaires(self) -> list[Questionnaire]:
        rows = self._query("SELECT * FROM questionnaires ORDER BY created_at DESC, id DESC")
        return [self._questionnaire(r) for r in rows]

    def list_questionnaires_by_status(self, status: QuestionnaireStatus) -> list[Questionnaire]:
        rows = self._query("SELECT * FROM questionnaires WHERE status = ? ORDER BY id", (status,))
        return [self._questionnaire(r) for r in rows]

    def get_spec(self, questionnaire_id: int) -> QuestionnaireSpec | None:
        rows = self._query("SELECT spec FROM questionnaires WHERE id = ?", (questionnaire_id,))
        return QuestionnaireSpec.model_validate_json(rows[0]["spec"]) if rows else None

    def set_questionnaire_status(
        self, questionnaire_id: int, status: QuestionnaireStatus, error: str | None = None
    ) -> None:
        with self._tx() as c:
            cur = c.execute(
                "UPDATE questionnaires SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                (status, error, _now(), questionnaire_id),
            )
        if cur.rowcount == 0:
            raise KeyError(f"no questionnaire {questionnaire_id}")

    def counts(self, questionnaire_id: int) -> Counts:
        row = self._query(
            "SELECT count(*) AS total, count(a.question_id) AS answered,"
            " coalesce(sum(a.status = ?), 0) AS needs_review,"
            " coalesce(sum(a.status IN (?, ?, ?)), 0) AS approved,"
            " coalesce(sum(a.status = ?), 0) AS prefilled"
            " FROM questions q LEFT JOIN answers a ON a.question_id = q.id WHERE q.questionnaire_id = ?",
            (
                AnswerStatus.NEEDS_REVIEW,
                AnswerStatus.APPROVED,
                AnswerStatus.EDITED,
                AnswerStatus.AUTO_APPROVED,
                AnswerStatus.PREFILLED,
                questionnaire_id,
            ),
        )[0]
        return Counts(**row)

    def _questionnaire(self, row: sqlite3.Row) -> Questionnaire:
        data = dict(row)
        del data["spec"]
        return Questionnaire(**data, counts=self.counts(row["id"]))

    # --- Questions and answers --------------------------------------------------------------

    def list_questions(self, questionnaire_id: int) -> list[StoredQuestion]:
        rows = self._query(_QUESTIONS_SQL + " WHERE q.questionnaire_id = ? ORDER BY q.id", (questionnaire_id,))
        return [_stored_question(r) for r in rows]

    def get_question(self, question_id: int) -> StoredQuestion | None:
        rows = self._query(_QUESTIONS_SQL + " WHERE q.id = ?", (question_id,))
        return _stored_question(rows[0]) if rows else None

    def save_answer(self, question_id: int, answer: Answer) -> Answer:
        saved = answer.model_copy(update={"updated_at": _now()})
        with self._tx() as c:
            c.execute(
                'INSERT INTO answers (question_id, "values", confidence, rationale, status, review_reasons,'
                " cited_ids, raw_response, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ' ON CONFLICT (question_id) DO UPDATE SET "values" = excluded."values",'
                " confidence = excluded.confidence, rationale = excluded.rationale, status = excluded.status,"
                " review_reasons = excluded.review_reasons, cited_ids = excluded.cited_ids,"
                " raw_response = excluded.raw_response, updated_at = excluded.updated_at",
                (
                    question_id,
                    json.dumps(saved.values),
                    saved.confidence,
                    saved.rationale,
                    saved.status,
                    json.dumps(saved.review_reasons),
                    json.dumps(saved.cited_ids),
                    None if saved.raw_response is None else json.dumps(saved.raw_response),
                    saved.updated_at,
                ),
            )
        return saved


_KB_DOCS_SQL = (
    "SELECT d.id, d.filename, d.sha256, d.ingested_at, count(e.id) AS entries"
    " FROM kb_documents d LEFT JOIN kb_entries e ON e.document_id = d.id"
)
_QUESTIONS_SQL = (
    'SELECT q.id, q.questionnaire_id, q.data, a.question_id AS answered, a."values", a.confidence, a.rationale,'
    " a.status, a.review_reasons, a.cited_ids, a.raw_response, a.updated_at"
    " FROM questions q LEFT JOIN answers a ON a.question_id = q.id"
)


def _kb_entry(row: sqlite3.Row) -> KbEntry:
    return KbEntry(
        id=row["id"],
        document_id=row["document_id"],
        question=row["question"],
        answer=row["answer"],
        values=json.loads(row["values"]),
        source=row["source"],
    )


def _stored_question(row: sqlite3.Row) -> StoredQuestion:
    answer = None
    if row["answered"] is not None:
        answer = Answer(
            values=json.loads(row["values"]),
            confidence=row["confidence"],
            rationale=row["rationale"],
            status=row["status"],
            review_reasons=json.loads(row["review_reasons"]),
            cited_ids=json.loads(row["cited_ids"]),
            raw_response=None if row["raw_response"] is None else json.loads(row["raw_response"]),
            updated_at=row["updated_at"],
        )
    return StoredQuestion(
        id=row["id"],
        questionnaire_id=row["questionnaire_id"],
        question=Question.model_validate_json(row["data"]),
        answer=answer,
    )
