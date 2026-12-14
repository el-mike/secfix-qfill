import hashlib

import openpyxl
import pytest
from openpyxl.worksheet.datavalidation import DataValidation

from qfill.xlsx.reader import ReaderError, open_workbook

SAMPLE = "templates/sample-questionnaire-empty_v4.xlsx"
PIEDPIPER = "templates/empty-questionnaire-piedpiper.xlsx"
OPTIONS = ["In place", "Partially in place", "Not in place", "Not applicable"]


@pytest.fixture(scope="module")
def sample(root_dir):
    return open_workbook(root_dir / SAMPLE)


@pytest.fixture(scope="module")
def piedpiper(root_dir):
    return open_workbook(root_dir / PIEDPIPER)


def test_sheet_part_paths(sample, piedpiper):
    assert [(s.name, s.part_path) for s in sample.sheets] == [
        ("Summary", "xl/worksheets/sheet1.xml"),
        ("access control", "xl/worksheets/sheet2.xml"),
        ("data security & cryptography", "xl/worksheets/sheet3.xml"),
    ]
    assert piedpiper.sheet("SaaS Questionnaire").part_path == "xl/worksheets/sheet2.xml"


@pytest.mark.parametrize("row", range(5, 10))
def test_list_validation_options(sample, row):
    ws = sample.sheet("access control")
    assert ws.list_options(row, 2) == OPTIONS  # B
    assert ws.list_options(row, 3) is None  # C has a custom validation, not a list


def test_custom_length_validation(sample):
    ws = sample.sheet("access control")
    assert ws.max_len(5, 3) == 4000  # C5
    assert ws.max_len(9, 6) == 4000  # F9
    assert ws.max_len(5, 2) is None  # B5


def test_hidden_columns(sample, piedpiper):
    # E, O, P, Q
    assert sample.sheet("access control").hidden_columns == {5, 15, 16, 17}
    assert sample.sheet("Summary").hidden_columns == {6, 20}  # F, T
    assert piedpiper.sheet("SaaS Questionnaire").hidden_columns == set()


def test_merged_ranges_and_text(piedpiper):
    ws = piedpiper.sheet("SaaS Questionnaire")
    assert {"C13:C16", "D13:D14", "C17:C24"} <= set(ws.merged_ranges())
    assert ws.text(14, 4) is None
    assert ws.merged_text(14, 4) == "Data Encryption"
    assert ws.merged_text(16, 3) == "Data Security"


def test_formulas_and_values(piedpiper, sample):
    ws = piedpiper.sheet("SaaS Questionnaire")
    assert ws.is_formula(13, 10)  # J13
    assert ws.text(13, 10) is None
    assert not ws.is_empty(13, 10)
    assert ws.is_empty(13, 9)  # I13
    assert piedpiper.sheet("Formulae").text(3, 11) == "1"  # 1.0 -> "1"
    assert sample.sheet("access control").text(4, 1) == "Question"


def test_reading_does_not_modify_file(root_dir):
    path = root_dir / PIEDPIPER
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    book = open_workbook(path)
    assert book.sha256 == before
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_relative_and_absolute_list_validation(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Q"
    for row, opts in ((1, ["a", "b"]), (2, ["c", "d"])):
        ws.cell(row, 24, opts[0])
        ws.cell(row, 25, opts[1])
    rel = DataValidation(type="list", formula1="X1:Y1")
    rel.add("B1:B2")
    absolute = DataValidation(type="list", formula1="$X$1:$Y$1")
    absolute.add("C1:C2")
    literal = DataValidation(type="list", formula1='"yes,no , n/a"')
    literal.add("D1")
    for dv in (rel, absolute, literal):
        ws.add_data_validation(dv)
    path = tmp_path / "dv.xlsx"
    wb.save(path)

    sheet = open_workbook(path).sheet("Q")
    assert sheet.list_options(1, 2) == ["a", "b"]
    assert sheet.list_options(2, 2) == ["c", "d"]  # relative ref shifts with the row
    assert sheet.list_options(2, 3) == ["a", "b"]  # absolute ref does not
    assert sheet.list_options(1, 4) == ["yes", "no", "n/a"]


def test_not_an_xlsx(tmp_path):
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"not a zip")
    with pytest.raises(ReaderError):
        open_workbook(path)
