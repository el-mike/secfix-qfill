"""Fill pipeline (T12): upload -> analyse -> store; fill -> answers; export -> write + verify.

Async end to end, so the web app can run it on its own event loop (one Anthropic client for the
app's lifetime) and the CLI with a single `asyncio.run`.
"""

from pathlib import Path

from pydantic import BaseModel

from qfill.analyse import LayoutAnalyser, analyse_workbook
from qfill.answer import AnalyseRequest, Answerer, answer_all, to_answer
from qfill.config import Settings
from qfill.kb.search import search
from qfill.policy import AnswerStatus
from qfill.store import (
    Answer,
    Questionnaire,
    QuestionnaireStatus,
    Store,
    StoredQuestion,
)
from qfill.xlsx.models import Question
from qfill.xlsx.reader import open_workbook
from qfill.xlsx.verify import VerifyReport, verify_workbook
from qfill.xlsx.writer import CellWrite, WriteError, fill_workbook

KB_HITS = 5
EXPORTABLE = (AnswerStatus.AUTO_APPROVED, AnswerStatus.APPROVED, AnswerStatus.EDITED)


class PipelineError(Exception):
    pass


class NotFound(PipelineError):
    pass


class PendingReview(PipelineError):
    def __init__(self, question_ids: list[int]):
        super().__init__(
            f"{len(question_ids)} question(s) still need review or an answer"
        )
        self.question_ids = question_ids


class ExportFailed(PipelineError):
    def __init__(self, message: str, report: VerifyReport | None = None):
        super().__init__(message)
        self.report = report


class Export(BaseModel):
    filename: str
    data: bytes
    report: VerifyReport


def kb_query(question: Question) -> str:
    return " ".join([*question.context.values(), question.text])


def _needs_answer(stored: StoredQuestion) -> bool:
    if stored.question.prefilled:
        return False
    return stored.answer is None or stored.answer.status is AnswerStatus.NEEDS_REVIEW


class Pipeline:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        layout_analyser: LayoutAnalyser,
        answerer: Answerer,
    ):
        self.store = store
        self.settings = settings
        self.layout_analyser = layout_analyser
        self.answerer = answerer

    @property
    def uploads_dir(self) -> Path:
        return self.settings.data_dir / "uploads"

    def _get(self, questionnaire_id: int) -> Questionnaire:
        q = self.store.get_questionnaire(questionnaire_id)
        if q is None:
            raise NotFound(f"no questionnaire {questionnaire_id}")
        return q

    async def create_questionnaire(
        self, filename: str, content: bytes
    ) -> Questionnaire:
        """Store the upload, run the analyse step and save the spec. Raises ReaderError,
        LayoutError or LayoutAnalysisError when the file can't be used."""
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.uploads_dir / f".incoming-{id(content)}.xlsx"
        tmp.write_bytes(content)
        try:
            book = open_workbook(tmp)
            path = self.uploads_dir / f"{book.sha256}.xlsx"
            tmp.replace(
                path
            )  # content-addressed: the same upload maps to the same file
        finally:
            tmp.unlink(missing_ok=True)
        book.path = path
        spec = await analyse_workbook(book, self.layout_analyser)
        created = self.store.create_questionnaire(
            filename=filename,
            source_path=path,
            spec=spec,
            threshold=self.settings.confidence_threshold,
        )
        for stored in self.store.list_questions(created.id):
            if stored.question.prefilled:
                self.store.save_answer(
                    stored.id,
                    Answer(
                        values=dict(stored.question.prefilled_values),
                        confidence=1.0,
                        rationale="Already filled in the uploaded questionnaire.",
                        status=AnswerStatus.PREFILLED,
                    ),
                )
        return self._get(created.id)

    async def run_fill(self, questionnaire_id: int) -> Questionnaire:
        """Answer every question that has no answer or needs review; human answers are kept."""
        questionnaire = self._get(questionnaire_id)
        self.store.set_questionnaire_status(
            questionnaire_id, QuestionnaireStatus.FILLING
        )
        try:
            pending = [
                s
                for s in self.store.list_questions(questionnaire_id)
                if _needs_answer(s)
            ]
            requests = [
                AnalyseRequest(
                    question=s.question,
                    hits=search(self.store, kb_query(s.question), KB_HITS),
                )
                for s in pending
            ]
            outcomes = await answer_all(
                self.answerer, requests, self.settings.llm_concurrency
            )
            for stored, request, outcome in zip(
                pending, requests, outcomes, strict=True
            ):
                self.store.save_answer(
                    stored.id, to_answer(request, outcome, questionnaire.threshold)
                )
            counts = self.store.counts(questionnaire_id)
            status = (
                QuestionnaireStatus.IN_REVIEW
                if counts.needs_review
                else QuestionnaireStatus.READY
            )
            self.store.set_questionnaire_status(questionnaire_id, status)
        except Exception as e:
            self.store.set_questionnaire_status(
                questionnaire_id,
                QuestionnaireStatus.FAILED,
                error=f"{type(e).__name__}: {e}",
            )
            raise
        return self._get(questionnaire_id)

    def export(self, questionnaire_id: int) -> Export:
        """Write approved answers into the original workbook and verify it (D5, D6)."""
        questionnaire = self._get(questionnaire_id)
        spec = self.store.get_spec(questionnaire_id)
        assert spec is not None
        questions = self.store.list_questions(questionnaire_id)
        pending = [
            s.id
            for s in questions
            if s.answer is None or s.answer.status is AnswerStatus.NEEDS_REVIEW
        ]
        if pending:
            raise PendingReview(pending)

        writes = []
        for s in questions:
            if s.answer.status not in EXPORTABLE:
                continue
            targets = {t.cell for t in s.question.targets}
            writes += [
                CellWrite(sheet=s.question.sheet, cell=cell, value=value)
                for cell, value in sorted(s.answer.values.items())
                if cell in targets
            ]
        source = Path(questionnaire.source_path).read_bytes()
        try:
            data = fill_workbook(source, spec, writes)
        except WriteError as e:
            raise ExportFailed(f"cannot write answers: {e}") from e
        report = verify_workbook(source, data, spec, writes)
        if not report.ok:
            raise ExportFailed("verification failed", report)
        filename = f"{Path(questionnaire.filename).stem}-filled.xlsx"
        return Export(filename=filename, data=data, report=report)
