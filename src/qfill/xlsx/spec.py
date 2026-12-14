"""Deterministic spec builder: applies a LayoutMapping to the workbook and validates it.

The layout analysis (qfill.analyse) decides *which* columns are filled; this module decides,
cell by cell, what becomes a Target, and rejects mappings that don't fit the workbook.
"""

from openpyxl.utils import column_index_from_string, get_column_letter

from qfill.xlsx.models import (
    AnswerColumn,
    Column,
    ColumnRole,
    LayoutMapping,
    Question,
    QuestionnaireSpec,
    SheetLayout,
    SheetSpec,
    Skipped,
    SkipReason,
    Target,
    TargetKind,
)
from qfill.xlsx.reader import ReaderError, SheetView, WorkbookView

MAX_SCALE_SPAN = 100


class LayoutError(Exception):
    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(
            message if not problems else f"{message}: " + "; ".join(problems)
        )
        self.problems = problems or []


def _col(letter: str) -> int | None:
    try:
        idx = column_index_from_string(letter.strip().upper())
    except ValueError:
        return None
    return idx


def _header(sheet: SheetView, row: int, col: int) -> str:
    text = sheet.text(row, col)
    first = text.splitlines()[0].strip() if text else ""
    return first or get_column_letter(col)


def _rating_scale(
    book: WorkbookView, answer: AnswerColumn, where: str, problems: list[str]
) -> tuple[list[str], dict[str, str] | None] | None:
    if answer.scale_key_range:
        try:
            rows = book.range_texts(answer.scale_key_range)
        except ReaderError as e:
            problems.append(f"{where}: scale_key_range {answer.scale_key_range!r}: {e}")
            return None
        labels = {}
        for row in rows:
            value = row[0]
            if value is None or not value.lstrip("-").isdigit():
                problems.append(f"{where}: scale key value {value!r} is not an integer")
                return None
            labels[value] = (row[1] if len(row) > 1 else None) or value
        if labels:
            return list(labels), labels
        problems.append(f"{where}: scale_key_range {answer.scale_key_range!r} is empty")
        return None
    lo, hi = answer.scale_min, answer.scale_max
    if lo is None or hi is None or not lo < hi or hi - lo > MAX_SCALE_SPAN:
        problems.append(f"{where}: rating needs scale_min < scale_max (got {lo}, {hi})")
        return None
    return [str(v) for v in range(lo, hi + 1)], None


def _target(
    sheet: SheetView,
    row: int,
    col: int,
    kind: TargetKind,
    scale: tuple[list[str], dict[str, str] | None] | None,
) -> Target:
    cell = f"{get_column_letter(col)}{row}"
    if kind is TargetKind.RATING and scale is not None:
        options, labels = scale
        return Target(cell=cell, kind=TargetKind.RATING, options=options, labels=labels)
    if kind is TargetKind.CHOICE and (options := sheet.list_options(row, col)):
        return Target(cell=cell, kind=TargetKind.CHOICE, options=options)
    # A choice with no option list on this cell can only be answered as free text.
    return Target(cell=cell, kind=TargetKind.TEXT, max_len=sheet.max_len(row, col))


def _build_sheet(
    book: WorkbookView, layout: SheetLayout, problems: list[str], skipped: list[Skipped]
) -> tuple[SheetSpec, list[Question]] | None:
    try:
        sheet = book.sheet(layout.sheet)
    except ReaderError:
        problems.append(f"unknown sheet {layout.sheet!r}")
        return None
    name = sheet.name
    header_row = layout.header_row
    if header_row is None or not 1 <= header_row < sheet.max_row:
        problems.append(f"{name}: header_row {header_row} outside the sheet")
        return None
    q_col = _col(layout.question_column or "")
    if q_col is None or q_col > sheet.max_column:
        problems.append(f"{name}: invalid question_column {layout.question_column!r}")
        return None

    used = {q_col}
    columns = [
        Column(
            letter=get_column_letter(q_col),
            header=_header(sheet, header_row, q_col),
            role=ColumnRole.QUESTION,
        )
    ]
    context_cols: list[tuple[int, str]] = []
    for letter in layout.context_columns:
        col = _col(letter)
        if col is None or col in used:
            problems.append(f"{name}: invalid or duplicate context column {letter!r}")
            continue
        used.add(col)
        header = _header(sheet, header_row, col)
        context_cols.append((col, header))
        columns.append(
            Column(
                letter=get_column_letter(col), header=header, role=ColumnRole.CONTEXT
            )
        )

    answer_cols: list[tuple[int, TargetKind, tuple | None]] = []
    for answer in layout.answer_columns:
        col = _col(answer.column)
        where = f"{name}!{answer.column}"
        if col is None or col in used:
            problems.append(f"{where}: invalid or duplicate answer column")
            continue
        used.add(col)
        letter = get_column_letter(col)
        if col in sheet.hidden_columns:
            skipped.append(Skipped(sheet=name, ref=letter, reason=SkipReason.HIDDEN))
            continue
        kind = TargetKind(answer.kind)
        scale = (
            _rating_scale(book, answer, where, problems)
            if kind is TargetKind.RATING
            else None
        )
        if kind is TargetKind.RATING and scale is None:
            continue
        answer_cols.append((col, kind, scale))
        columns.append(
            Column(
                letter=letter,
                header=_header(sheet, header_row, col),
                role=ColumnRole(kind.value),
            )
        )

    for ignored in layout.ignored_columns:
        if (col := _col(ignored.column)) is not None and col not in used:
            skipped.append(
                Skipped(
                    sheet=name,
                    ref=get_column_letter(col),
                    reason=SkipReason(ignored.reason),
                    note=ignored.note,
                )
            )

    if not answer_cols:
        problems.append(f"{name}: no usable answer column")
        return None

    questions = []
    for row in range(header_row + 1, sheet.max_row + 1):
        text = sheet.text(row, q_col)
        if text is None:
            continue
        context = {
            header: value
            for col, header in context_cols
            if (value := sheet.merged_text(row, col)) is not None
        }
        targets: list[Target] = []
        prefilled_values: dict[str, str] = {}
        for col, kind, scale in answer_cols:
            cell = f"{get_column_letter(col)}{row}"
            if (
                sheet.value(row, col) is None
            ):  # truly empty: the writer splices only <c/>
                targets.append(_target(sheet, row, col, kind, scale))
            elif sheet.is_formula(row, col):
                skipped.append(Skipped(sheet=name, ref=cell, reason=SkipReason.FORMULA))
            else:
                prefilled_values[cell] = sheet.text(row, col) or ""
                skipped.append(
                    Skipped(sheet=name, ref=cell, reason=SkipReason.HAS_VALUE)
                )
        questions.append(
            Question(
                id=f"{name}!{row}",
                sheet=name,
                row=row,
                text=text,
                context=context,
                targets=targets,
                prefilled_values=prefilled_values,
            )
        )
    if not questions:
        problems.append(f"{name}: no question rows below header row {header_row}")
        return None

    columns.sort(key=lambda c: _col(c.letter) or 0)
    spec = SheetSpec(
        name=name, part_path=sheet.part_path, header_row=header_row, columns=columns
    )
    return spec, questions


def build_spec(book: WorkbookView, mapping: LayoutMapping) -> QuestionnaireSpec:
    problems: list[str] = []
    skipped: list[Skipped] = []
    sheets: list[SheetSpec] = []
    questions: list[Question] = []
    for layout in mapping.sheets:
        if not layout.is_questionnaire:
            continue
        result = _build_sheet(book, layout, problems, skipped)
        if result is not None:
            sheets.append(result[0])
            questions.extend(result[1])
    if problems:
        raise LayoutError("layout mapping does not fit the workbook", problems)
    if not sheets:
        raise LayoutError("no questionnaire sheet found")
    return QuestionnaireSpec(
        source_sha256=book.sha256, sheets=sheets, questions=questions, skipped=skipped
    )
