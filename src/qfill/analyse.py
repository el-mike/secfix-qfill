"""Layout analysis: Claude reads a deterministic workbook profile and decides what must be filled.

The result (a LayoutMapping) is cached per workbook hash, model and prompt version, so the same
file always yields the same mapping. Turning the mapping into cells is deterministic (xlsx/spec.py).
"""

import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from anthropic import AsyncAnthropic

from qfill.xlsx.models import LayoutMapping, QuestionnaireSpec
from qfill.xlsx.profile import render_workbook
from qfill.xlsx.reader import WorkbookView
from qfill.xlsx.spec import build_spec

if TYPE_CHECKING:
    from qfill.config import Settings

PROMPT_VERSION = "layout-v1"

SYSTEM_PROMPT = """\
You analyse the layout of a spreadsheet questionnaire that a vendor (the responder) must fill in \
for a requester. You receive a text profile of every sheet: per-column statistics (hidden columns \
are marked), merged ranges, data validations with their resolved options, and the non-empty cells \
by row. Empty cells are not listed.

Decide, for every sheet, whether it holds questions the responder must answer, and if so:
- header_row: the row of the table header above the questions.
- question_column: the column holding the question text for each row.
- context_columns: columns that group or qualify the questions (for example a category, section or \
item label, often merged over several rows). They are read, never filled.
- answer_columns: the columns the responder must fill for each question, with their kind:
  - choice: the answer must be one of a fixed option list (usually a list data validation).
  - rating: the answer is an integer on a numeric scale. Give scale_min and scale_max, and if the \
workbook contains a key or legend for the scale, give its range as scale_key_range: two columns \
wide (value, label), sheet-qualified, e.g. 'Sheet name'!K3:L7.
  - text: free text.
- ignored_columns: every other column of the table that has a header, with the reason:
  - follow_up: follow-up questions/answers, handled later.
  - attachment: file/evidence attachments.
  - requester_owned: values set by the requester, not the responder (weights, priorities, \
requester notes).
  - computed: values derived from other cells (formulas, scores, status flags).
  - other: anything else that must not be filled.

Rules:
- Only list a column as an answer column if the responder is expected to type into it for each \
question. When unsure, ignore it and say why in its note.
- Hidden columns are helper columns; never list them as answer columns.
- Instructions, summaries, dashboards, lookup tables and legends are not questionnaires: set \
is_questionnaire to false and leave the other fields empty.
- Use exact sheet names and column letters from the profile. Return every sheet once."""


class LayoutAnalysisError(Exception):
    pass


class LayoutAnalyser(Protocol):
    async def analyse(self, book: WorkbookView) -> LayoutMapping: ...


class ClaudeLayoutAnalyser:
    def __init__(
        self, client: AsyncAnthropic, model: str, cache_dir: Path | None = None
    ):
        self.client = client
        self.model = model
        self.cache_dir = cache_dir

    def _cache_path(self, book: WorkbookView) -> Path | None:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{book.sha256}.{self.model}.{PROMPT_VERSION}.json"

    async def analyse(self, book: WorkbookView) -> LayoutMapping:
        cache_path = self._cache_path(book)
        if cache_path is not None and cache_path.exists():
            return LayoutMapping.model_validate_json(cache_path.read_text())

        response = await self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "high"},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": render_workbook(book)}],
            output_format=LayoutMapping,
        )
        if response.stop_reason == "refusal":
            raise LayoutAnalysisError("layout analysis was refused by the model")
        if response.stop_reason == "max_tokens":
            raise LayoutAnalysisError("layout analysis hit max_tokens")
        mapping = response.parsed_output
        if mapping is None:
            raise LayoutAnalysisError("layout analysis returned no structured output")

        if cache_path is not None:
            _write_atomic(cache_path, mapping.model_dump_json(indent=2))
        return mapping


class StaticLayoutAnalyser:
    """Returns a fixed mapping; for tests and for replaying a saved mapping."""

    def __init__(self, mapping: LayoutMapping):
        self.mapping = mapping

    async def analyse(self, book: WorkbookView) -> LayoutMapping:
        return self.mapping

    @classmethod
    def from_file(cls, path: str | Path) -> "StaticLayoutAnalyser":
        return cls(LayoutMapping.model_validate(json.loads(Path(path).read_text())))


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


async def analyse_workbook(
    book: WorkbookView, analyser: LayoutAnalyser
) -> QuestionnaireSpec:
    """The analyse step: LLM layout mapping, then deterministic, validated spec."""
    return build_spec(book, await analyser.analyse(book))


def default_layout_analyser(settings: "Settings") -> ClaudeLayoutAnalyser:
    """Claude analyser with the mapping cache in `<data_dir>/layouts` (shared by CLI and web)."""
    return ClaudeLayoutAnalyser(
        AsyncAnthropic(api_key=settings.anthropic_api_key, max_retries=3),
        settings.model,
        cache_dir=settings.data_dir / "layouts",
    )
