import io

import openpyxl
import pytest
from xlsx_helpers import PIEDPIPER, SAMPLE, answers_for, read_part, spec_for

from qfill.xlsx.models import Target, TargetKind
from qfill.xlsx.writer import (
    CellWrite,
    WriteError,
    fill_workbook,
    set_full_calc_on_load,
    splice_cells,
)

PP_SHEET = "SaaS Questionnaire"


@pytest.fixture(scope="module")
def pp():
    spec = spec_for(PIEDPIPER)
    return PIEDPIPER.read_bytes(), spec


@pytest.fixture(scope="module")
def sample():
    spec = spec_for(SAMPLE)
    return SAMPLE.read_bytes(), spec


# --- Filling both templates -----------------------------------------------------


@pytest.mark.parametrize("which", ["pp", "sample"])
def test_fill_reads_back_with_openpyxl(which, request):
    source, spec = request.getfixturevalue(which)
    writes = answers_for(spec)
    wb = openpyxl.load_workbook(io.BytesIO(fill_workbook(source, spec, writes)))
    for w in writes:
        assert wb[w.sheet][w.cell].value == w.value, w


@pytest.mark.parametrize("which", ["pp", "sample"])
def test_fill_is_deterministic(which, request):
    source, spec = request.getfixturevalue(which)
    writes = answers_for(spec)
    assert fill_workbook(source, spec, writes) == fill_workbook(source, spec, writes)


def test_cell_fragments_keep_style_and_escape_text(pp):
    source, spec = pp
    writes = [
        CellWrite(sheet=PP_SHEET, cell="G13", value=5),
        CellWrite(sheet=PP_SHEET, cell="I13", value="a < b & c\r\nnext\x00\x0bline"),
    ]
    xml = read_part(fill_workbook(source, spec, writes), "xl/worksheets/sheet2.xml")
    assert b'<c r="G13" s="24"><v>5</v></c>' in xml
    assert (
        b'<c r="I13" s="25" t="inlineStr"><is><t xml:space="preserve">'
        b"a &lt; b &amp; c\nnextline</t></is></c>"
    ) in xml


def test_missing_cell_is_inserted_in_column_order(pp):
    source, spec = pp
    xml = read_part(
        fill_workbook(source, spec, [CellWrite(sheet=PP_SHEET, cell="I20", value="x")]),
        "xl/worksheets/sheet2.xml",
    )
    # I20 has no <c> in the template; the column sets no style, so none is added.
    assert (
        b'<c r="H20" s="23"/><c r="I20" t="inlineStr"><is><t xml:space="preserve">x</t></is></c>'
        b'<c r="J20" s="26"'
    ) in xml


def test_inserted_cell_takes_row_then_column_style():
    target = Target(cell="C1", kind=TargetKind.TEXT)
    cols = b'<cols><col min="3" max="4" style="7"/></cols>'
    row = b'<row r="1"><c r="A1" s="1"/><c r="E1" s="2"/></row>'
    xml = splice_cells(
        cols + b"<sheetData>" + row + b"</sheetData>", [("C1", target, "v")]
    )
    assert b'<c r="A1" s="1"/><c r="C1" s="7" t="inlineStr">' in xml
    row = b'<row r="1" s="9" customFormat="1"><c r="A1" s="1"/></row>'
    xml = splice_cells(
        cols + b"<sheetData>" + row + b"</sheetData>", [("C1", target, "v")]
    )
    assert b'<c r="A1" s="1"/><c r="C1" s="9" t="inlineStr">' in xml


def test_workbook_calcpr_only_change(pp):
    source, spec = pp
    before = read_part(source, "xl/workbook.xml")
    after = read_part(fill_workbook(source, spec, answers_for(spec)), "xl/workbook.xml")
    assert after == before.replace(b"<calcPr/>", b'<calcPr fullCalcOnLoad="1"/>')
    unforced = fill_workbook(source, spec, answers_for(spec), force_recalc=False)
    assert read_part(unforced, "xl/workbook.xml") == before


@pytest.mark.parametrize(
    "xml, expected",
    [
        (
            b"<workbook><calcPr/></workbook>",
            b'<workbook><calcPr fullCalcOnLoad="1"/></workbook>',
        ),
        (
            b'<workbook><calcPr calcId="191029" fullCalcOnLoad="0"/></workbook>',
            b'<workbook><calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>',
        ),
        (
            b"<workbook><sheets/><extLst/></workbook>",
            b'<workbook><sheets/><calcPr fullCalcOnLoad="1"/><extLst/></workbook>',
        ),
        (
            b"<workbook><sheets/></workbook>",
            b'<workbook><sheets/><calcPr fullCalcOnLoad="1"/></workbook>',
        ),
    ],
)
def test_set_full_calc_on_load(xml, expected):
    assert set_full_calc_on_load(xml) == expected


# --- Refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    "write, message",
    [
        (
            CellWrite(sheet=PP_SHEET, cell="F13", value="5"),
            "not a target",
        ),  # requester-owned
        (
            CellWrite(sheet=PP_SHEET, cell="E13", value="x"),
            "not a target",
        ),  # question cell
        (CellWrite(sheet=PP_SHEET, cell="G13", value=9), "not in"),
        (CellWrite(sheet=PP_SHEET, cell="G13", value="4"), "must be an int"),
        (CellWrite(sheet=PP_SHEET, cell="I13", value=4), "must be a string"),
    ],
)
def test_invalid_writes_refused(pp, write, message):
    source, spec = pp
    with pytest.raises(WriteError, match=message):
        fill_workbook(source, spec, [write])


def test_choice_and_length_limits(sample):
    source, spec = sample
    with pytest.raises(WriteError, match="is not one of"):
        fill_workbook(
            source, spec, [CellWrite(sheet="access control", cell="B5", value="Yes")]
        )
    with pytest.raises(WriteError, match="limit 4000"):
        fill_workbook(
            source,
            spec,
            [CellWrite(sheet="access control", cell="C5", value="x" * 4001)],
        )


def test_written_twice_refused(pp):
    source, spec = pp
    w = CellWrite(sheet=PP_SHEET, cell="I13", value="x")
    with pytest.raises(WriteError, match="written twice"):
        fill_workbook(source, spec, [w, w])


def test_source_must_match_spec(pp, sample):
    _, spec = pp
    with pytest.raises(WriteError, match="sha256"):
        fill_workbook(sample[0], spec, [])


def test_splice_refuses_non_empty_and_unplaceable_cells():
    target = Target(cell="A1", kind=TargetKind.TEXT)
    with pytest.raises(WriteError, match="not empty"):
        splice_cells(
            b'<row r="1"><c r="A1" t="s"><v>3</v></c></row>', [("A1", target, "x")]
        )
    with pytest.raises(WriteError, match="not empty"):
        splice_cells(
            b'<row r="1"><c r="A1"><f>1+1</f><v></v></c></row>', [("A1", target, "x")]
        )
    for empty in (
        b'<c r="A1" s="3" t="n"/>',
        b'<c r="A1" s="3"><v></v></c>',
        b'<c r="A1" s="3"></c>',
    ):
        xml = splice_cells(b'<row r="1">' + empty + b"</row>", [("A1", target, "x")])
        assert xml.startswith(b'<row r="1"><c r="A1" s="3" t="inlineStr"><is>')
    with pytest.raises(WriteError, match="exactly one"):
        splice_cells(b'<row r="1"><c r="A1"/><c r="A1"/></row>', [("A1", target, "x")])
    with pytest.raises(WriteError, match="no non-empty <row"):
        splice_cells(b'<row r="2"><c r="A2"/></row>', [("A1", target, "x")])
    with pytest.raises(WriteError, match="no non-empty <row"):
        splice_cells(b'<row r="1"/>', [("A1", target, "x")])
