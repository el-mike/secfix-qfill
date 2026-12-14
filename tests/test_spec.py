"""build_spec: applying a layout mapping to a workbook, deterministically."""

import json

import openpyxl
import pytest

from qfill.xlsx.models import ColumnRole, LayoutMapping, SkipReason, TargetKind
from qfill.xlsx.reader import open_workbook
from qfill.xlsx.spec import LayoutError, build_spec

SAMPLE = "templates/sample-questionnaire-empty_v4.xlsx"
PIEDPIPER = "templates/empty-questionnaire-piedpiper.xlsx"
KB = "kb/completed-questionnaire-piedpiper-v4.xlsx"
OPTIONS = ["In place", "Partially in place", "Not in place", "Not applicable"]
RATING_LABELS = {
    "1": "Does not meet Criter",
    "2": "Some Deficiencies",
    "3": "Acceptable",
    "4": "Meets criteria with some deficiencies",
    "5": "Completely meets criteria",
}


def load_mapping(root_dir, workbook: str) -> dict:
    name = workbook.rsplit("/", 1)[-1].removesuffix(".xlsx")
    return json.loads(
        (root_dir / "tests/fixtures/layouts" / f"{name}.json").read_text()
    )


def spec_for(root_dir, workbook: str, mapping: dict | None = None):
    mapping = mapping if mapping is not None else load_mapping(root_dir, workbook)
    return build_spec(
        open_workbook(root_dir / workbook), LayoutMapping.model_validate(mapping)
    )


@pytest.fixture(scope="module")
def piedpiper(root_dir):
    return spec_for(root_dir, PIEDPIPER)


@pytest.fixture(scope="module")
def sample(root_dir):
    return spec_for(root_dir, SAMPLE)


# --- Pied Piper -----------------------------------------------------------------


def test_piedpiper_columns_and_skips(piedpiper):
    (sheet,) = piedpiper.sheets
    assert (sheet.name, sheet.header_row, sheet.part_path) == (
        "SaaS Questionnaire",
        12,
        "xl/worksheets/sheet2.xml",
    )
    assert [(c.letter, c.role, c.header) for c in sheet.columns] == [
        ("C", ColumnRole.CONTEXT, "Category"),
        ("D", ColumnRole.CONTEXT, "Item"),
        ("E", ColumnRole.QUESTION, "Specifics"),
        ("G", ColumnRole.RATING, "Vendor Supplied Rating"),
        ("I", ColumnRole.TEXT, "Vendor Comments / Notes"),
    ]
    assert [(s.ref, s.reason) for s in piedpiper.skipped] == [
        ("F", SkipReason.REQUESTER_OWNED),
        ("H", SkipReason.COMPUTED),
        ("J", SkipReason.COMPUTED),
    ]


def test_piedpiper_questions_and_targets(piedpiper):
    qs = piedpiper.questions
    assert [q.row for q in qs] == list(range(13, 25))
    for q in qs:
        assert q.id == f"SaaS Questionnaire!{q.row}"
        rating, text = q.targets
        assert (rating.cell, rating.kind, rating.options, rating.labels) == (
            f"G{q.row}",
            TargetKind.RATING,
            ["1", "2", "3", "4", "5"],
            RATING_LABELS,
        )
        assert (text.cell, text.kind, text.max_len) == (
            f"I{q.row}",
            TargetKind.TEXT,
            None,
        )


def test_piedpiper_context_from_merged_cells(piedpiper):
    by_row = {q.row: q for q in piedpiper.questions}
    assert by_row[13].text == "Data at rest (includes backups)"
    assert by_row[14].context == {
        "Category": "Data Security",
        "Item": "Data Encryption",
    }
    assert by_row[22].context == {
        "Category": "Access Management",
        "Item": "Password Management",
    }
    assert by_row[24].context == {"Category": "Access Management"}  # D24 is empty


# --- Sample ---------------------------------------------------------------------


def test_sample_sheets_and_skips(sample):
    assert [(s.name, s.header_row, s.part_path) for s in sample.sheets] == [
        ("access control", 4, "xl/worksheets/sheet2.xml"),
        ("data security & cryptography", 4, "xl/worksheets/sheet3.xml"),
    ]
    for name in ("access control", "data security & cryptography"):
        assert {(s.ref, s.reason) for s in sample.skipped if s.sheet == name} == {
            ("D", SkipReason.ATTACHMENT),
            ("E", SkipReason.FOLLOW_UP),
            ("F", SkipReason.FOLLOW_UP),
        }


def test_sample_questions_and_targets(sample):
    qs = sample.questions
    assert [(q.sheet, q.row) for q in qs] == [
        (sheet, row)
        for sheet in ("access control", "data security & cryptography")
        for row in range(5, 10)
    ]
    for q in qs:
        assert q.context == {}
        choice, text = q.targets
        assert (choice.cell, choice.kind, choice.options) == (
            f"B{q.row}",
            TargetKind.CHOICE,
            OPTIONS,
        )
        assert (text.cell, text.kind, text.max_len) == (
            f"C{q.row}",
            TargetKind.TEXT,
            4000,
        )


# --- Code-enforced rules --------------------------------------------------------


def test_filled_answer_cells_are_not_targets(root_dir):
    spec = spec_for(root_dir, KB)
    assert len(spec.questions) == 12
    assert all(q.targets == [] for q in spec.questions)


def test_hidden_answer_column_is_skipped(root_dir):
    mapping = load_mapping(root_dir, SAMPLE)
    for sheet in mapping["sheets"][1:]:
        sheet["answer_columns"].append({"column": "E", "kind": "text"})  # E is hidden
        sheet["ignored_columns"] = [
            c for c in sheet["ignored_columns"] if c["column"] != "E"
        ]
    spec = spec_for(root_dir, SAMPLE, mapping)
    assert all(t.cell[0] != "E" for q in spec.questions for t in q.targets)
    assert {
        (s.sheet, s.ref) for s in spec.skipped if s.reason is SkipReason.HIDDEN
    } == {
        ("access control", "E"),
        ("data security & cryptography", "E"),
    }


def test_choice_without_option_list_becomes_text(root_dir):
    mapping = load_mapping(root_dir, PIEDPIPER)
    mapping["sheets"][1]["answer_columns"][1]["kind"] = (
        "choice"  # I has no list validation
    )
    spec = spec_for(root_dir, PIEDPIPER, mapping)
    assert {q.targets[1].kind for q in spec.questions} == {TargetKind.TEXT}


def test_rating_without_key_uses_min_max(root_dir):
    mapping = load_mapping(root_dir, PIEDPIPER)
    mapping["sheets"][1]["answer_columns"][0]["scale_key_range"] = None
    spec = spec_for(root_dir, PIEDPIPER, mapping)
    rating = spec.questions[0].targets[0]
    assert (rating.options, rating.labels) == (["1", "2", "3", "4", "5"], None)


@pytest.mark.parametrize(
    "mutate, problem",
    [
        (lambda s: s.update(sheet="Nope"), "unknown sheet"),
        (lambda s: s.update(header_row=500), "header_row"),
        (lambda s: s.update(question_column="1A"), "question_column"),
        (lambda s: s.update(question_column="Z"), "no question rows"),
        (lambda s: s.update(answer_columns=[]), "no usable answer column"),
        (
            lambda s: s["answer_columns"].append({"column": "E", "kind": "text"}),
            "duplicate",
        ),
        (
            lambda s: s["answer_columns"][0].update(scale_key_range="'Formulae'!L3:L7"),
            "not an integer",
        ),
        (
            lambda s: s["answer_columns"][0].update(
                scale_key_range=None, scale_max=None
            ),
            "scale_min < scale_max",
        ),
    ],
)
def test_invalid_mappings_fail_loudly(root_dir, mutate, problem):
    mapping = load_mapping(root_dir, PIEDPIPER)
    mutate(mapping["sheets"][1])
    with pytest.raises(LayoutError, match=problem):
        spec_for(root_dir, PIEDPIPER, mapping)


def test_no_questionnaire_sheet(root_dir):
    mapping = load_mapping(root_dir, PIEDPIPER)
    mapping["sheets"][1]["is_questionnaire"] = False
    with pytest.raises(LayoutError, match="no questionnaire sheet"):
        spec_for(root_dir, PIEDPIPER, mapping)


def test_build_spec_is_deterministic(root_dir):
    for name in (SAMPLE, PIEDPIPER):
        assert spec_for(root_dir, name) == spec_for(root_dir, name)


# --- Prefilled cells (D10) ------------------------------------------------------


def test_fully_filled_questions_are_prefilled(root_dir):
    spec = spec_for(root_dir, KB)
    by_row = {q.row: q for q in spec.questions}
    assert all(q.prefilled for q in spec.questions)
    values = by_row[13].prefilled_values
    assert set(values) == {"G13", "I13"}
    assert values["G13"] == "0"
    assert values["I13"].startswith("All data at rest")
    cell_skips = [s for s in spec.skipped if s.reason is SkipReason.HAS_VALUE]
    assert len(cell_skips) == 24  # 12 questions x (G, I)


def test_partially_filled_question(root_dir, tmp_path):
    # Test-only copy edited with openpyxl (the app never saves through openpyxl).
    wb = openpyxl.load_workbook(root_dir / PIEDPIPER)
    ws = wb["SaaS Questionnaire"]
    ws["I13"] = "Already answered"
    ws["G14"] = "=1+1"
    path = tmp_path / "partial.xlsx"
    wb.save(path)

    mapping = LayoutMapping.model_validate(load_mapping(root_dir, PIEDPIPER))
    spec = build_spec(open_workbook(path), mapping)
    by_row = {q.row: q for q in spec.questions}

    q13 = by_row[13]
    assert [t.cell for t in q13.targets] == ["G13"]
    assert q13.prefilled_values == {"I13": "Already answered"}
    assert not q13.prefilled

    q14 = by_row[14]
    assert [t.cell for t in q14.targets] == ["I14"]
    assert q14.prefilled_values == {}  # formulas are never answers

    assert {(s.ref, s.reason) for s in spec.skipped if len(s.ref) > 1} == {
        ("I13", SkipReason.HAS_VALUE),
        ("G14", SkipReason.FORMULA),
    }
    assert all(not q.prefilled_values for row, q in by_row.items() if row != 13)


def test_template_questions_are_not_prefilled(piedpiper, sample):
    for spec in (piedpiper, sample):
        assert not any(q.prefilled or q.prefilled_values for q in spec.questions)
        assert not any(
            s.reason in (SkipReason.HAS_VALUE, SkipReason.FORMULA) for s in spec.skipped
        )
