"""Deterministic, vocabulary-free text profile of a workbook: the input to the layout analysis."""

import json

from openpyxl.utils import get_column_letter

from qfill.xlsx.reader import SheetView, WorkbookView

MAX_ROWS_PER_SHEET = 60  # non-empty rows shown per sheet
MAX_CELL_CHARS = 120


def _cell_repr(sheet: SheetView, row: int, col: int) -> str | None:
    value = sheet.value(row, col)
    if value is None:
        return None
    if sheet.is_formula(row, col):
        text = str(value) if str(value).startswith("=") else f"={value}"
        return "formula " + json.dumps(text[:MAX_CELL_CHARS])
    text = sheet.text(row, col)
    if text is None:
        return None
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS] + "…"
    return json.dumps(text, ensure_ascii=False)


def _validations(sheet: SheetView) -> list[str]:
    lines = []
    for dv in sheet.ws.data_validations.dataValidation:
        ranges = list(dv.sqref.ranges)
        top, left = min((r.min_row, r.min_col) for r in ranges)
        line = f"- {dv.type} on {dv.sqref}: formula {json.dumps(dv.formula1)}"
        if dv.type == "list" and (options := sheet.list_options(top, left)):
            line += f" -> options {json.dumps(options, ensure_ascii=False)}"
        if (max_len := sheet.max_len(top, left)) is not None:
            line += f" -> max length {max_len}"
        lines.append(line)
    return lines


def _column_summary(sheet: SheetView) -> list[str]:
    stats: dict[int, list[int]] = {}
    for row, col, _ in sheet.cells():
        entry = stats.setdefault(col, [0, 0])
        entry[1 if sheet.is_formula(row, col) else 0] += 1
    lines = []
    for col in sorted(stats.keys() | sheet.hidden_columns):
        literal, formula = stats.get(col, [0, 0])
        hidden = " hidden" if col in sheet.hidden_columns else ""
        lines.append(
            f"- {get_column_letter(col)}:{hidden} {literal} values, {formula} formulas"
        )
    return lines


def render_sheet(sheet: SheetView) -> str:
    rows: dict[int, list[str]] = {}
    for row, col, _ in sheet.cells():
        if (text := _cell_repr(sheet, row, col)) is not None:
            rows.setdefault(row, []).append(f"{get_column_letter(col)}={text}")
    shown = sorted(rows)[:MAX_ROWS_PER_SHEET]
    out = [
        (
            f"## Sheet {json.dumps(sheet.name, ensure_ascii=False)} "
            f"(used range A1:{get_column_letter(sheet.max_column)}{sheet.max_row})"
        ),
        "Columns:",
        *(_column_summary(sheet) or ["- (empty sheet)"]),
    ]
    if merged := sheet.merged_ranges():
        out.append("Merged ranges: " + ", ".join(sorted(merged)))
    if validations := _validations(sheet):
        out += ["Data validations:", *validations]
    out.append("Cells (row: column=value):")
    out += [f"R{row}: " + " | ".join(rows[row]) for row in shown]
    if len(rows) > len(shown):
        out.append(f"... {len(rows) - len(shown)} more non-empty rows not shown")
    return "\n".join(out)


def render_workbook(book: WorkbookView) -> str:
    return "\n\n".join(render_sheet(sheet) for sheet in book.sheets)
