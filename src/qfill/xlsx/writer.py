"""Byte-splice writer (D6): fills target cells without re-serializing any part.

Every zip entry is copied with its original ZipInfo, in order. In a sheet part, only the exact
bytes of each target's empty <c .../> element are replaced; in xl/workbook.xml only <calcPr>
(D4: fullCalcOnLoad="1"). lxml is used only to check each new cell fragment.
"""

import hashlib
import io
import re
import zipfile
from collections.abc import Sequence
from xml.sax.saxutils import escape

from lxml import etree
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string
from pydantic import BaseModel

from qfill.xlsx.models import QuestionnaireSpec, Target, TargetKind
from qfill.xlsx.xmlparts import (
    CALCPR_RE,
    attr,
    calcpr_insert_position,
    cell_columns,
    cell_matches,
    column_style,
    row_matches,
)

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
WORKBOOK_PART = "xl/workbook.xml"
EXCEL_MAX_CELL_CHARS = 32_767
_ILLEGAL_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_FULL_CALC_RE = re.compile(rb'\sfullCalcOnLoad="[^"]*"')
_TYPE_ATTR_RE = re.compile(rb'\st="[^"]*"')
_EMPTY_VALUE_RE = re.compile(
    rb"<(?:[A-Za-z_][\w.-]*:)?v\s*/>|<(?P<p>(?:[A-Za-z_][\w.-]*:)?)v>\s*</(?P=p)v>"
)


class WriteError(Exception):
    pass


class CellWrite(BaseModel):
    sheet: str
    cell: str
    value: str | int


def clean_text(value: str) -> str:
    """Text as it will be stored: XML-illegal characters removed, newlines normalized."""
    return _ILLEGAL_XML_CHARS.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))


def _check_value(target: Target, value: str | int, where: str) -> str:
    if target.kind is TargetKind.RATING:
        if isinstance(value, bool) or not isinstance(value, int):
            raise WriteError(f"{where}: rating must be an int, got {value!r}")
        if target.options and str(value) not in target.options:
            raise WriteError(f"{where}: rating {value} not in {target.options}")
        return str(value)
    if not isinstance(value, str):
        raise WriteError(
            f"{where}: {target.kind} value must be a string, got {value!r}"
        )
    text = clean_text(value)
    if target.kind is TargetKind.CHOICE and text not in (target.options or []):
        raise WriteError(f"{where}: {text!r} is not one of {target.options}")
    limit = min(target.max_len or EXCEL_MAX_CELL_CHARS, EXCEL_MAX_CELL_CHARS)
    if len(text) > limit:
        raise WriteError(f"{where}: text is {len(text)} chars, limit {limit}")
    return text


def _fragment(prefix: bytes, attrs: bytes, kind: TargetKind, text: str) -> bytes:
    p = prefix
    if kind is TargetKind.RATING:
        return b"<%sc%s><%sv>%s</%sv></%sc>" % (p, attrs, p, text.encode(), p, p)
    body = escape(text).encode("utf-8")
    return (
        b'<%sc%s t="inlineStr"><%sis><%st xml:space="preserve">%s</%st></%sis></%sc>'
        % (p, attrs, p, p, body, p, p, p)
    )


def _check_fragment(prefix: bytes, fragment: bytes, expected: str) -> None:
    ns = (
        b' xmlns="%s"' % NS_MAIN.encode()
        if not prefix
        else b' xmlns:%s="%s"' % (prefix[:-1], NS_MAIN.encode())
    )
    root = etree.fromstring(b"<%sroot%s>%s</%sroot>" % (prefix, ns, fragment, prefix))
    text = "".join(root.itertext())
    if text != expected:
        raise WriteError(f"cell fragment does not round-trip: {text!r} != {expected!r}")


def _insert_cell(
    xml: bytes, cell: str, target: Target, text: str
) -> tuple[int, int, bytes]:
    """A target with no <c> element: insert one into its existing <row>, in column order.

    The style is what Excel applies to a new cell: the row's (if customFormat), else the
    column's, else none.
    """
    letters, row = coordinate_from_string(cell)
    col = column_index_from_string(letters)
    rows = row_matches(xml, row)
    if len(rows) != 1 or rows[0]["empty"]:
        raise WriteError(
            f'{cell}: no <c> element and no non-empty <row r="{row}"> to insert into'
        )
    r = rows[0]
    style = None
    if attr(r["attrs"], "customFormat") in ("1", "true"):
        style = attr(r["attrs"], "s")
    if style is None:
        style = column_style(xml, col)
    attrs = b' r="%s"' % cell.encode() + (b' s="%s"' % style.encode() if style else b"")
    fragment = _fragment(r["p"], attrs, target.kind, text)
    _check_fragment(r["p"], fragment, text)
    body_start = r.start("body")
    offset = next(
        (
            off
            for letters_, off in cell_columns(r["body"])
            if column_index_from_string(letters_) > col
        ),
        len(r["body"]),
    )
    pos = body_start + offset
    return pos, pos, fragment


def splice_cells(xml: bytes, writes: Sequence[tuple[str, Target, str]]) -> bytes:
    """Replace each target's empty <c/> element. `writes` holds (cell, target, cleaned value)."""
    edits = []
    for cell, target, text in writes:
        matches = cell_matches(xml, cell)
        if not matches:
            edits.append(_insert_cell(xml, cell, target, text))
            continue
        if len(matches) != 1:
            raise WriteError(
                f"{cell}: expected exactly one <c> element, found {len(matches)}"
            )
        m = matches[0]
        if m["body"] is not None and _EMPTY_VALUE_RE.sub(b"", m["body"]).strip():
            raise WriteError(f"{cell}: target cell is not empty")
        # An empty cell may still carry a type (e.g. t="n"); ours replaces it.
        attrs = _TYPE_ATTR_RE.sub(b"", m["attrs"]).rstrip()
        fragment = _fragment(m["p"], attrs, target.kind, text)
        _check_fragment(m["p"], fragment, text)
        edits.append((m.start(), m.end(), fragment))
    out, pos = [], 0
    for start, end, fragment in sorted(edits):
        out += [xml[pos:start], fragment]
        pos = end
    out.append(xml[pos:])
    return b"".join(out)


def set_full_calc_on_load(workbook_xml: bytes) -> bytes:
    matches = list(CALCPR_RE.finditer(workbook_xml))
    if len(matches) > 1:
        raise WriteError("xl/workbook.xml: more than one <calcPr>")
    if not matches:
        pos = calcpr_insert_position(workbook_xml)
        if pos is None:
            raise WriteError("xl/workbook.xml: cannot place <calcPr>")
        return workbook_xml[:pos] + b'<calcPr fullCalcOnLoad="1"/>' + workbook_xml[pos:]
    m = matches[0]
    attrs = _FULL_CALC_RE.sub(b"", m["attrs"]).rstrip()
    tag = b'<%scalcPr%s fullCalcOnLoad="1"/>' % (m["p"], attrs)
    return workbook_xml[: m.start()] + tag + workbook_xml[m.end() :]


def fill_workbook(
    source: bytes,
    spec: QuestionnaireSpec,
    writes: Sequence[CellWrite],
    *,
    force_recalc: bool = True,
) -> bytes:
    """Return a copy of `source` with `writes` spliced in. Raises WriteError on any problem."""
    if hashlib.sha256(source).hexdigest() != spec.source_sha256:
        raise WriteError("source workbook does not match the spec (sha256 differs)")
    targets = {(q.sheet, t.cell): t for q in spec.questions for t in q.targets}
    parts = {s.name: s.part_path for s in spec.sheets}

    by_part: dict[str, list[tuple[str, Target, str]]] = {}
    seen = set()
    for w in writes:
        key = (w.sheet, w.cell)
        where = f"{w.sheet}!{w.cell}"
        if key not in targets:
            raise WriteError(f"{where}: not a target cell of the spec")
        if key in seen:
            raise WriteError(f"{where}: written twice")
        seen.add(key)
        text = _check_value(targets[key], w.value, where)
        by_part.setdefault(parts[w.sheet], []).append((w.cell, targets[key], text))

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as zin, zipfile.ZipFile(out, "w") as zout:
        names = set(zin.namelist())
        for part in by_part:
            if part not in names:
                raise WriteError(f"{part}: missing from the workbook")
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename in by_part:
                data = splice_cells(data, by_part[info.filename])
            elif info.filename == WORKBOOK_PART and force_recalc:
                data = set_full_calc_on_load(data)
            external_attr = info.external_attr
            zout.writestr(info, data, compress_type=info.compress_type)
            # writestr turns external_attr 0 into 0o600 << 16; the central directory is only
            # written on close, so restore the original value.
            zout.infolist()[-1].external_attr = external_attr
    return out.getvalue()
