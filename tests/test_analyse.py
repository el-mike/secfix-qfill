"""Layout analysis: profile rendering and the Claude call, with a fake client."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from qfill.analyse import (
    SYSTEM_PROMPT,
    ClaudeLayoutAnalyser,
    LayoutAnalysisError,
    StaticLayoutAnalyser,
    analyse_workbook,
)
from qfill.xlsx.models import LayoutMapping
from qfill.xlsx.profile import render_workbook
from qfill.xlsx.reader import open_workbook

PIEDPIPER = "templates/empty-questionnaire-piedpiper.xlsx"
SAMPLE = "templates/sample-questionnaire-empty_v4.xlsx"
MAPPING_FILE = "tests/fixtures/layouts/empty-questionnaire-piedpiper.json"


class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class FakeClient:
    def __init__(self, response):
        self.beta = SimpleNamespace(messages=FakeMessages(response))

    @property
    def calls(self):
        return self.beta.messages.calls


def fake_response(mapping, stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, parsed_output=mapping)


@pytest.fixture
def mapping(root_dir):
    return LayoutMapping.model_validate(
        json.loads((root_dir / MAPPING_FILE).read_text())
    )


@pytest.fixture
def book(root_dir):
    return open_workbook(root_dir / PIEDPIPER)


# --- Profile --------------------------------------------------------------------


def test_profile_lists_sheets_headers_validations_and_hidden_columns(root_dir):
    pp = render_workbook(open_workbook(root_dir / PIEDPIPER))
    for expected in (
        '## Sheet "SaaS Questionnaire"',
        '## Sheet "Formulae"',
        'G="Vendor Supplied Rating"',
        'F="Hooli\\nWeighting*"',
        "Merged ranges: C13:C16, C17:C24",
        'J=formula "=IF($F13=5,',
    ):
        assert expected in pp

    sample = render_workbook(open_workbook(root_dir / SAMPLE))
    assert (
        '-> options ["In place", "Partially in place", "Not in place", "Not applicable"]'
        in sample
    )
    assert "-> max length 4000" in sample
    assert "- E: hidden" in sample


def test_profile_is_deterministic(root_dir):
    assert render_workbook(open_workbook(root_dir / SAMPLE)) == render_workbook(
        open_workbook(root_dir / SAMPLE)
    )


# --- Claude analyser ------------------------------------------------------------


def test_request_shape(book, mapping):
    client = FakeClient(fake_response(mapping))
    result = asyncio.run(
        ClaudeLayoutAnalyser(client, "claude-sonnet-5-5").analyse(book)
    )
    assert result == mapping
    (call,) = client.calls
    assert call["model"] == "claude-sonnet-5-5"
    assert call["output_format"] is LayoutMapping
    assert call["system"] == SYSTEM_PROMPT
    assert call["fallbacks"] == "default"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["messages"] == [{"role": "user", "content": render_workbook(book)}]


def test_mapping_is_cached_per_workbook(tmp_path, book, mapping):
    client = FakeClient(fake_response(mapping))
    analyser = ClaudeLayoutAnalyser(client, "m", cache_dir=tmp_path)
    first = asyncio.run(analyser.analyse(book))
    second = asyncio.run(analyser.analyse(book))
    assert first == second == mapping
    assert len(client.calls) == 1
    assert len(list(tmp_path.glob(f"{book.sha256}.m.*.json"))) == 1


@pytest.mark.parametrize(
    "response, message",
    [
        (fake_response(None, "refusal"), "refused"),
        (fake_response(None, "max_tokens"), "max_tokens"),
        (fake_response(None), "no structured output"),
    ],
)
def test_bad_responses_raise(book, response, message):
    analyser = ClaudeLayoutAnalyser(FakeClient(response), "m")
    with pytest.raises(LayoutAnalysisError, match=message):
        asyncio.run(analyser.analyse(book))


def test_analyse_workbook_builds_spec(root_dir, book):
    spec = asyncio.run(
        analyse_workbook(book, StaticLayoutAnalyser.from_file(root_dir / MAPPING_FILE))
    )
    assert len(spec.questions) == 12
    assert spec.source_sha256 == book.sha256
