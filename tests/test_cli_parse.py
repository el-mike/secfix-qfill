import json

from qfill.cli import main

PIEDPIPER = "templates/empty-questionnaire-piedpiper.xlsx"
LAYOUT = "tests/fixtures/layouts/empty-questionnaire-piedpiper.json"


def test_parse_with_saved_layout(root_dir, capsys):
    assert (
        main(["parse", str(root_dir / PIEDPIPER), "--layout", str(root_dir / LAYOUT)])
        == 0
    )
    spec = json.loads(capsys.readouterr().out)
    assert len(spec["questions"]) == 12
    assert spec["questions"][0]["prefilled"] is False
    assert {(s["ref"], s["reason"]) for s in spec["skipped"]} == {
        ("F", "requester_owned"),
        ("H", "computed"),
        ("J", "computed"),
    }


def test_parse_bad_mapping_lists_problems(root_dir, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "sheets": [
                    {
                        "sheet": "SaaS Questionnaire",
                        "is_questionnaire": True,
                        "note": "n",
                        "header_row": 12,
                        "question_column": "E",
                        "answer_columns": [{"column": "E", "kind": "text"}],
                    }
                ]
            }
        )
    )
    assert main(["parse", str(root_dir / PIEDPIPER), "--layout", str(bad)]) == 1
    err = capsys.readouterr().err
    assert "duplicate answer column" in err and "no usable answer column" in err


def test_parse_invalid_layout_file(root_dir, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert main(["parse", str(root_dir / PIEDPIPER), "--layout", str(bad)]) == 2
    assert "invalid layout mapping" in capsys.readouterr().err


def test_parse_not_an_xlsx(tmp_path, capsys):
    path = tmp_path / "x.xlsx"
    path.write_bytes(b"nope")
    assert main(["parse", str(path), "--layout", "unused.json"]) == 2
    assert "not a readable .xlsx" in capsys.readouterr().err
