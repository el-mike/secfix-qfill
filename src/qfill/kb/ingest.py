"""Ingest completed questionnaires into the KB, idempotent by file sha256.

A KB file goes through the same analyse step as an upload (layout mapping, then spec). Its
answer cells are already filled, so instead of targets we read the answer columns of each
question row: one KB entry per question with at least one filled answer cell.
"""

import hashlib
from pathlib import Path

from openpyxl.utils import column_index_from_string
from pydantic import BaseModel

from qfill.analyse import LayoutAnalyser, analyse_workbook
from qfill.store import NewKbEntry, Store
from qfill.xlsx.models import ColumnRole, QuestionnaireSpec
from qfill.xlsx.reader import WorkbookView, open_workbook
from qfill.xlsx.spec import LayoutError

ANSWER_ROLES = (ColumnRole.TEXT, ColumnRole.CHOICE, ColumnRole.RATING)


class IngestResult(BaseModel):
    ingested: list[str]
    skipped: list[str]
    entries_total: int


class KbLayoutError(Exception):
    def __init__(self, filename: str, error: LayoutError):
        super().__init__(f"{filename}: {error}")
        self.filename = filename
        self.problems = error.problems or [str(error)]


def kb_files(directory: str | Path) -> list[Path]:
    return sorted(p for p in Path(directory).glob("*.xlsx") if not p.name.startswith("~$"))


def _scalar(value: object) -> int | float | str:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int | float | str):
        return value
    return str(value)


def extract_entries(book: WorkbookView, spec: QuestionnaireSpec, filename: str) -> list[NewKbEntry]:
    entries = []
    for sheet_spec in spec.sheets:
        sheet = book.sheet(sheet_spec.name)
        answer_cols = [c for c in sheet_spec.columns if c.role in ANSWER_ROLES]
        for q in (q for q in spec.questions if q.sheet == sheet_spec.name):
            values: dict[str, int | float | str] = {}
            texts: list[str] = []
            source_cell = None
            for column in answer_cols:
                col = column_index_from_string(column.letter)
                if sheet.is_formula(q.row, col) or (text := sheet.text(q.row, col)) is None:
                    continue
                value = text if column.role is ColumnRole.TEXT else _scalar(sheet.value(q.row, col))
                values[column.header] = value
                if column.role is ColumnRole.TEXT:
                    texts.append(text)
                if source_cell is None or (column.role is ColumnRole.TEXT and len(texts) == 1):
                    source_cell = f"{column.letter}{q.row}"
            if not values:
                continue
            answer = "\n".join(texts) or "; ".join(f"{h}: {v}" for h, v in values.items())
            entries.append(
                NewKbEntry(
                    question=" / ".join([*q.context.values(), q.text]),
                    answer=answer,
                    values=values,
                    source=f"{filename}!{q.sheet}!{source_cell}",
                )
            )
    return entries


async def ingest(store: Store, directory: str | Path, analyser: LayoutAnalyser) -> IngestResult:
    """Ingest every .xlsx in `directory`; files already in the store (same sha256) are skipped."""
    ingested, skipped = [], []
    for path in kb_files(directory):
        if store.kb_document_by_sha(hashlib.sha256(path.read_bytes()).hexdigest()) is not None:
            skipped.append(path.name)
            continue
        book = open_workbook(path)
        try:
            spec = await analyse_workbook(book, analyser)
        except LayoutError as e:
            raise KbLayoutError(path.name, e) from e
        store.add_kb_document(path.name, book.sha256, extract_entries(book, spec, path.name))
        ingested.append(path.name)
    return IngestResult(ingested=ingested, skipped=skipped, entries_total=store.count_kb_entries())
