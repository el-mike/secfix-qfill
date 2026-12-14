"""Verifier: proves a filled workbook equals the original except for target cells and <calcPr>.

It does not trust the writer: it re-locates elements in both files, puts the original bytes of
every allowed element back into the output, and then requires byte equality with the input.
"""

import io
import zipfile
from collections.abc import Sequence

from lxml import etree
from pydantic import BaseModel

from qfill.xlsx.models import QuestionnaireSpec
from qfill.xlsx.writer import WORKBOOK_PART, CellWrite, clean_text
from qfill.xlsx.xmlparts import CALCPR_RE, cell_matches

_ZIPINFO_FIELDS = ("filename", "date_time", "compress_type", "external_attr", "comment")


class VerifyReport(BaseModel):
    ok: bool
    changed_parts: list[str]
    changed_cells: list[str]  # "Sheet!A1"
    unexpected_diffs: list[str]


def _first_diff(a: bytes, b: bytes) -> str:
    i = next(
        (i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y),
        min(len(a), len(b)),
    )
    return f"first difference at byte {i}: {a[max(0, i - 30) : i + 30]!r} vs {b[max(0, i - 30) : i + 30]!r}"


def _restore_cells(
    original: bytes, filled: bytes, cells: list[str], part: str, problems: list[str]
) -> tuple[bytes, list[str]]:
    """Put back the original bytes of each allowed cell; return restored output + changed cells."""
    edits, changed = [], []
    for cell in cells:
        before, after = cell_matches(original, cell), cell_matches(filled, cell)
        if not before and len(after) == 1:  # inserted by the writer: take it out again
            edits.append((after[0].start(), after[0].end(), b""))
            changed.append(cell)
            continue
        if len(before) != 1 or len(after) != 1:
            if before or after:
                problems.append(
                    f"{part}: {cell} found {len(before)}x in input, {len(after)}x in output"
                )
            continue
        if before[0].group(0) != after[0].group(0):
            edits.append((after[0].start(), after[0].end(), before[0].group(0)))
            changed.append(cell)
    out, pos = [], 0
    for start, end, original_bytes in sorted(edits):
        out += [filled[pos:start], original_bytes]
        pos = end
    out.append(filled[pos:])
    return b"".join(out), changed


def _restore_calcpr(original: bytes, filled: bytes) -> bytes:
    before, after = CALCPR_RE.search(original), CALCPR_RE.search(filled)
    if after is None:
        return filled
    replacement = before.group(0) if before else b""
    return filled[: after.start()] + replacement + filled[after.end() :]


def _cell_text(xml: bytes, cell: str) -> str | None:
    """Text content of a cell element (inline string or value), or None if not found once."""
    matches = cell_matches(xml, cell)
    if len(matches) != 1:
        return None
    m = matches[0]
    ns = b' xmlns:%s="urn:x"' % m["p"][:-1] if m["p"] else b""
    root = etree.fromstring(b"<root%s>%s</root>" % (ns, m.group(0)))
    return "".join(root.itertext())


def verify_workbook(
    original: bytes,
    filled: bytes,
    spec: QuestionnaireSpec,
    writes: Sequence[CellWrite] | None = None,
) -> VerifyReport:
    problems: list[str] = []
    changed_parts: list[str] = []
    changed_cells: list[str] = []
    allowed: dict[str, tuple[str, list[str]]] = {}
    part_of = {s.name: s.part_path for s in spec.sheets}
    for q in spec.questions:
        sheet, cells = allowed.setdefault(part_of[q.sheet], (q.sheet, []))
        cells.extend(t.cell for t in q.targets)

    with (
        zipfile.ZipFile(io.BytesIO(original)) as zin,
        zipfile.ZipFile(io.BytesIO(filled)) as zout,
    ):
        infos_in, infos_out = zin.infolist(), zout.infolist()
        if [i.filename for i in infos_in] != [i.filename for i in infos_out]:
            problems.append("zip entries differ in names or order")
            return VerifyReport(
                ok=False, changed_parts=[], changed_cells=[], unexpected_diffs=problems
            )
        for a, b in zip(infos_in, infos_out, strict=True):
            for field in _ZIPINFO_FIELDS:
                if getattr(a, field) != getattr(b, field):
                    problems.append(f"{a.filename}: zip entry {field} differs")
            data_in, data_out = zin.read(a), zout.read(b)
            if data_in == data_out:
                continue
            changed_parts.append(a.filename)
            restored = data_out
            if a.filename in allowed:
                sheet, cells = allowed[a.filename]
                restored, changed = _restore_cells(
                    data_in, data_out, cells, a.filename, problems
                )
                changed_cells += [f"{sheet}!{c}" for c in changed]
            elif a.filename == WORKBOOK_PART:
                restored = _restore_calcpr(data_in, data_out)
            if restored != data_in:
                problems.append(
                    f"{a.filename}: changed outside allowed cells; {_first_diff(data_in, restored)}"
                )

        for w in writes or []:
            part = part_of.get(w.sheet)
            if part is None:
                problems.append(f"{w.sheet}!{w.cell}: unknown sheet")
                continue
            text = _cell_text(zout.read(part), w.cell)
            if text is None:
                problems.append(f"{w.sheet}!{w.cell}: cell not found once in output")
                continue
            expected = str(w.value) if isinstance(w.value, int) else clean_text(w.value)
            if text != expected:
                problems.append(
                    f"{w.sheet}!{w.cell}: holds {text!r}, expected {expected!r}"
                )

    return VerifyReport(
        ok=not problems,
        changed_parts=changed_parts,
        changed_cells=changed_cells,
        unexpected_diffs=problems,
    )
