"""Live layout analysis against Claude. Opt-in: QFILL_LIVE_TESTS=1 (costs tokens).

Checks the decisions the analyse step must make on its own for the two templates, without
any template-specific strings in the code.
"""

import asyncio
import os

import pytest
from anthropic import AsyncAnthropic

from qfill.analyse import ClaudeLayoutAnalyser, analyse_workbook
from qfill.config import Settings
from qfill.xlsx.models import TargetKind
from qfill.xlsx.reader import open_workbook

pytestmark = pytest.mark.skipif(
    os.environ.get("QFILL_LIVE_TESTS") != "1", reason="set QFILL_LIVE_TESTS=1 to run"
)


def analyse(path):
    analyser = ClaudeLayoutAnalyser(AsyncAnthropic(), Settings.from_env().model)
    return asyncio.run(analyse_workbook(open_workbook(path), analyser))


def answer_columns(spec, sheet):
    (s,) = [s for s in spec.sheets if s.name == sheet]
    return {
        c.letter: c.role.value
        for c in s.columns
        if c.role.value in {"text", "choice", "rating"}
    }


def test_live_piedpiper(root_dir):
    spec = analyse(root_dir / "templates/empty-questionnaire-piedpiper.xlsx")
    assert [s.name for s in spec.sheets] == ["SaaS Questionnaire"]
    assert answer_columns(spec, "SaaS Questionnaire") == {"G": "rating", "I": "text"}
    assert len(spec.questions) == 12
    rating = spec.questions[0].targets[0]
    assert rating.kind is TargetKind.RATING
    assert rating.options == ["1", "2", "3", "4", "5"]


def test_live_sample(root_dir):
    spec = analyse(root_dir / "templates/sample-questionnaire-empty_v4.xlsx")
    assert [s.name for s in spec.sheets] == [
        "access control",
        "data security & cryptography",
    ]
    for sheet in ("access control", "data security & cryptography"):
        assert answer_columns(spec, sheet) == {"B": "choice", "C": "text"}
    assert len(spec.questions) == 10
