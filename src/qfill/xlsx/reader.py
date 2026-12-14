"""Read-only workbook access built on openpyxl. Never saves: writing is done by byte splicing."""

import hashlib
import posixpath
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from lxml import etree
from openpyxl.utils import column_index_from_string
from openpyxl.worksheet.worksheet import Worksheet

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"

# A1 or A1:B2 reference, optionally sheet-qualified, with optional $ anchors.
_REF_RE = re.compile(
    r"^(?:(?P<sheet>'(?:[^']|'')+'|[^'!]+)!)?"
    r"(?P<c1>\$?[A-Z]{1,3})(?P<r1>\$?\d+)"
    r"(?::(?P<c2>\$?[A-Z]{1,3})(?P<r2>\$?\d+))?$"
)
# Custom length checks: LTE(LEN(C5),(4000)) or LEN(C5)<=4000.
_LTE_LEN_RE = re.compile(r"^LTE\(LEN\([^()]*\),\(?(\d+)\)?\)$", re.IGNORECASE)
_LEN_LE_RE = re.compile(r"^LEN\([^()]*\)\s*<=\s*(\d+)$", re.IGNORECASE)


class ReaderError(Exception):
    pass


def _shift(part: str, delta: int, *, is_col: bool) -> int:
    """Resolve one row/column endpoint; relative endpoints move with the validated cell."""
    absolute = part.startswith("$")
    part = part.lstrip("$")
    base = column_index_from_string(part) if is_col else int(part)
    return base if absolute else base + delta


def _cell_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


@dataclass
class SheetView:
    name: str
    part_path: str
    ws: Worksheet
    max_row: int
    max_column: int
    hidden_columns: set[int]
    _cells: dict[tuple[int, int], Any] = field(repr=False)
    _formulas: set[tuple[int, int]] = field(repr=False)
    _merged_anchor: dict[tuple[int, int], tuple[int, int]] = field(repr=False)
    _book: "WorkbookView" = field(repr=False)

    def value(self, row: int, col: int) -> Any:
        return self._cells.get((row, col))

    def is_formula(self, row: int, col: int) -> bool:
        return (row, col) in self._formulas

    def is_empty(self, row: int, col: int) -> bool:
        return self.value(row, col) is None or (
            not self.is_formula(row, col) and _cell_text(self.value(row, col)) is None
        )

    def text(self, row: int, col: int) -> str | None:
        """Stripped text of a literal value; None for empty or formula cells."""
        if self.is_formula(row, col):
            return None
        return _cell_text(self.value(row, col))

    def merged_text(self, row: int, col: int) -> str | None:
        """Text of the cell, or of the top-left cell of the merged range it belongs to."""
        anchor = self._merged_anchor.get((row, col), (row, col))
        return self.text(*anchor)

    def cells(self) -> Iterator[tuple[int, int, Any]]:
        for (row, col), value in sorted(self._cells.items()):
            yield row, col, value

    def merged_ranges(self) -> list[str]:
        return [str(r) for r in self.ws.merged_cells.ranges]

    def _validations_at(self, row: int, col: int):
        for dv in self.ws.data_validations.dataValidation:
            ranges = list(dv.sqref.ranges)
            if any(
                r.min_row <= row <= r.max_row and r.min_col <= col <= r.max_col
                for r in ranges
            ):
                # Relative references in the formula are relative to the top-left validated cell.
                top, left = min((r.min_row, r.min_col) for r in ranges)
                yield dv, row - top, col - left

    def list_options(self, row: int, col: int) -> list[str] | None:
        """Options of a list data validation covering the cell, or None."""
        for dv, drow, dcol in self._validations_at(row, col):
            if dv.type != "list" or not dv.formula1:
                continue
            formula = dv.formula1.lstrip("=").strip()
            if formula.startswith('"') and formula.endswith('"'):
                return [o.strip() for o in formula[1:-1].split(",") if o.strip()]
            m = _REF_RE.match(formula)
            if not m:
                return None  # defined names etc. are not supported
            sheet = self
            if m["sheet"]:
                sheet = self._book.sheet(m["sheet"].strip("'").replace("''", "'"))
            c1 = _shift(m["c1"], dcol, is_col=True)
            r1 = _shift(m["r1"], drow, is_col=False)
            c2 = _shift(m["c2"], dcol, is_col=True) if m["c2"] else c1
            r2 = _shift(m["r2"], drow, is_col=False) if m["r2"] else r1
            options = [
                t
                for r in range(r1, r2 + 1)
                for c in range(c1, c2 + 1)
                if (t := sheet.text(r, c)) is not None
            ]
            return options or None
        return None

    def max_len(self, row: int, col: int) -> int | None:
        """Max text length from a data validation covering the cell, or None."""
        for dv, _, _ in self._validations_at(row, col):
            formula = (dv.formula1 or "").lstrip("=").strip()
            if dv.type == "custom":
                m = _LTE_LEN_RE.match(formula) or _LEN_LE_RE.match(formula)
                if m:
                    return int(m[1])
            elif (
                dv.type == "textLength"
                and dv.operator in ("lessThanOrEqual", "lessThan")
                and formula.isdigit()
            ):
                return int(formula) - (1 if dv.operator == "lessThan" else 0)
        return None


@dataclass
class WorkbookView:
    path: Path
    sha256: str
    sheets: list[SheetView]

    def sheet(self, name: str) -> SheetView:
        for s in self.sheets:
            if s.name == name:
                return s
        raise ReaderError(f"no sheet named {name!r}")

    def range_texts(self, ref: str) -> list[list[str | None]]:
        """Cell texts of a sheet-qualified range like 'Sheet'!K3:L7, row by row."""
        m = _REF_RE.match(ref.strip().lstrip("="))
        if not m or not m["sheet"]:
            raise ReaderError(f"not a sheet-qualified range: {ref!r}")
        sheet = self.sheet(m["sheet"].strip("'").replace("''", "'"))
        c1, r1 = _shift(m["c1"], 0, is_col=True), _shift(m["r1"], 0, is_col=False)
        c2 = _shift(m["c2"], 0, is_col=True) if m["c2"] else c1
        r2 = _shift(m["r2"], 0, is_col=False) if m["r2"] else r1
        return [
            [sheet.text(r, c) for c in range(c1, c2 + 1)] for r in range(r1, r2 + 1)
        ]


def _sheet_parts(zf: zipfile.ZipFile) -> dict[str, str]:
    """Map sheet name -> zip part path, via xl/workbook.xml and its rels."""
    workbook = etree.fromstring(zf.read("xl/workbook.xml"))
    rels = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {
        r.get("Id"): r.get("Target")
        for r in rels.iter(f"{{{_NS_PKG_REL}}}Relationship")
    }
    parts = {}
    for sheet in workbook.iter(f"{{{_NS_MAIN}}}sheet"):
        target = targets[sheet.get(f"{{{_NS_REL}}}id")]
        if target.startswith("/"):
            parts[sheet.get("name")] = target.lstrip("/")
        else:
            parts[sheet.get("name")] = posixpath.normpath(posixpath.join("xl", target))
    return parts


def _hidden_columns(ws: Worksheet) -> set[int]:
    hidden = set()
    for dim in ws.column_dimensions.values():
        if dim.hidden:
            hidden.update(range(dim.min, dim.max + 1))
    return hidden


def open_workbook(path: str | Path) -> WorkbookView:
    path = Path(path)
    data = path.read_bytes()
    try:
        with zipfile.ZipFile(path) as zf:
            parts = _sheet_parts(zf)
        wb = openpyxl.load_workbook(path, data_only=False)
    except (zipfile.BadZipFile, KeyError, etree.XMLSyntaxError, OSError) as e:
        raise ReaderError(f"not a readable .xlsx: {e}") from e

    book = WorkbookView(path=path, sha256=hashlib.sha256(data).hexdigest(), sheets=[])
    for ws in wb.worksheets:
        max_row, max_col = ws.max_row, ws.max_column
        cells, formulas = {}, set()
        for row in ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col):
            for c in row:
                if c.value is not None:
                    cells[(c.row, c.column)] = c.value
                    if c.data_type == "f":
                        formulas.add((c.row, c.column))
        merged = {}
        for rng in ws.merged_cells.ranges:
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    merged[(r, c)] = (rng.min_row, rng.min_col)
        book.sheets.append(
            SheetView(
                name=ws.title,
                part_path=parts[ws.title],
                ws=ws,
                max_row=max_row,
                max_column=max_col,
                hidden_columns=_hidden_columns(ws),
                _cells=cells,
                _formulas=formulas,
                _merged_anchor=merged,
                _book=book,
            )
        )
    return book
