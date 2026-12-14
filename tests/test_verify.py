import io

import openpyxl
import pytest
from xlsx_helpers import (
    PIEDPIPER,
    SAMPLE,
    answers_for,
    read_part,
    rewrite_part,
    spec_for,
)

from qfill.xlsx.verify import verify_workbook
from qfill.xlsx.writer import CellWrite, fill_workbook

PP_SHEET = "SaaS Questionnaire"


def filled(path, spec=None):
    spec = spec or spec_for(path)
    source = path.read_bytes()
    writes = answers_for(spec)
    return source, fill_workbook(source, spec, writes), spec, writes


@pytest.mark.parametrize(
    "path, parts, cells",
    [
        (PIEDPIPER, ["xl/worksheets/sheet2.xml", "xl/workbook.xml"], 24),
        (
            SAMPLE,
            ["xl/workbook.xml", "xl/worksheets/sheet2.xml", "xl/worksheets/sheet3.xml"],
            20,
        ),
    ],
)
def test_filled_templates_verify(path, parts, cells):
    source, out, spec, writes = filled(path)
    report = verify_workbook(source, out, spec, writes)
    assert report.ok, report.unexpected_diffs
    assert report.changed_parts == parts
    assert len(report.changed_cells) == cells


def test_unchanged_copy_verifies():
    source = SAMPLE.read_bytes()
    spec = spec_for(SAMPLE)
    out = fill_workbook(source, spec, [], force_recalc=False)
    report = verify_workbook(source, out, spec)
    assert report.ok and report.changed_parts == [] and report.changed_cells == []


def test_change_in_untouched_part_fails():
    source, out, spec, writes = filled(PIEDPIPER)
    bad = rewrite_part(out, "xl/styles.xml", lambda b: b.replace(b"<", b" <", 1))
    report = verify_workbook(source, bad, spec, writes)
    assert not report.ok
    assert any(
        d.startswith("xl/styles.xml: changed outside") for d in report.unexpected_diffs
    )


def test_change_to_non_target_cell_in_sheet_fails():
    source, out, spec, writes = filled(PIEDPIPER)
    bad = rewrite_part(
        out,
        "xl/worksheets/sheet2.xml",
        lambda b: b.replace(b'<c r="H13" s="23"/>', b'<c r="H13" s="24"/>'),
    )
    report = verify_workbook(source, bad, spec, writes)
    assert not report.ok
    assert "xl/worksheets/sheet2.xml: changed outside" in report.unexpected_diffs[0]


def test_extra_workbook_change_besides_calcpr_fails():
    source, out, spec, writes = filled(SAMPLE)
    bad = rewrite_part(
        out, "xl/workbook.xml", lambda b: b.replace(b"<sheets>", b"<sheets >", 1)
    )
    assert not verify_workbook(source, bad, spec, writes).ok


def test_written_values_are_checked():
    source, out, spec, writes = filled(PIEDPIPER)
    wrong = [
        w if w.cell != "I14" else CellWrite(sheet=PP_SHEET, cell="I14", value="other")
        for w in writes
    ]
    report = verify_workbook(source, out, spec, wrong)
    assert not report.ok
    assert any("I14: holds" in d for d in report.unexpected_diffs)


def test_prefilled_cells_stay_byte_identical(tmp_path):
    # Test-only copy edited with openpyxl (the app never saves through openpyxl).
    wb = openpyxl.load_workbook(PIEDPIPER)
    wb[PP_SHEET]["I13"] = "Prefilled by the customer"
    path = tmp_path / "partial.xlsx"
    wb.save(path)
    spec = spec_for(path, layout="empty-questionnaire-piedpiper")
    source, out, spec, writes = filled(path, spec)
    assert all(w.cell != "I13" for w in writes)
    report = verify_workbook(source, out, spec, writes)
    assert report.ok, report.unexpected_diffs
    sheet = "xl/worksheets/sheet2.xml"
    before, after = read_part(source, sheet), read_part(out, sheet)
    start = before.index(b'<c r="I13"')
    end = before.index(b"</c>", start) + 4
    assert before[start:end] in after
    assert (
        openpyxl.load_workbook(io.BytesIO(out))[PP_SHEET]["I13"].value
        == "Prefilled by the customer"
    )
