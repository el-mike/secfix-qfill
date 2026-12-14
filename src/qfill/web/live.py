"""The real `QfillService`: the T12 pipeline and the SQLite store behind the JSON API."""

import logging
from datetime import datetime
from typing import Literal

from anthropic import AnthropicError

from qfill.analyse import LayoutAnalysisError
from qfill.pipeline import ExportFailed, NotFound, PendingReview, Pipeline
from qfill.policy import AnswerStatus
from qfill.store import Answer, Questionnaire, QuestionnaireStatus, StoredQuestion
from qfill.web.kb import StoreKb
from qfill.web.schemas import (
    AnswerView,
    Citation,
    Counts,
    Download,
    EditBody,
    IngestResult,
    KbList,
    QuestionnaireDetail,
    QuestionnaireList,
    QuestionnaireSummary,
    QuestionView,
    ReviewBody,
    ReviewResult,
    TargetView,
)
from qfill.web.service import ApiError
from qfill.xlsx.models import Target, TargetKind
from qfill.xlsx.reader import ReaderError
from qfill.xlsx.spec import LayoutError

log = logging.getLogger(__name__)

RATING_MIN, RATING_MAX = 1, 5
_NO_QUESTION_ROWS = "no question rows below header row"  # spec.py's problem text for an empty table


class PipelineService:
    def __init__(self, pipeline: Pipeline, kb: StoreKb):
        self.pipeline = pipeline
        self.store = pipeline.store
        self.kb = kb

    # ---- questionnaires -------------------------------------------------------------------

    def list_questionnaires(self) -> QuestionnaireList:
        return QuestionnaireList(items=[_summary(q) for q in self.store.list_questionnaires()])

    async def create_questionnaire(self, filename: str, content: bytes) -> QuestionnaireSummary:
        try:
            created = await self.pipeline.create_questionnaire(filename, content)
        except ReaderError as e:
            raise ApiError(400, "invalid_file", "The file is not a readable .xlsx.") from e
        except LayoutError as e:
            problems = e.problems or [str(e)]
            if all(_NO_QUESTION_ROWS in p for p in problems):
                raise ApiError(422, "no_questions", "A question table was found, but it has no question rows.",
                               problems=problems) from e
            raise ApiError(422, "unsupported_layout", "No fillable question table was detected.",
                           problems=problems) from e
        except (LayoutAnalysisError, AnthropicError) as e:
            raise ApiError(502, "layout_analysis_failed", f"Layout analysis failed: {e}") from e
        return _summary(created)

    def get_questionnaire(
        self, qid: int, status: str | None = None, sort: Literal["confidence"] | None = None
    ) -> QuestionnaireDetail:
        questionnaire = self._get(qid)
        stored = self.store.list_questions(qid)
        views = self._views(stored)
        if status:
            views = [v for v in views if v.answer and v.answer.status == status]
        if sort == "confidence":
            views.sort(key=lambda v: v.answer.confidence if v.answer else -1.0)
        return QuestionnaireDetail(**_summary(questionnaire).model_dump(), questions=views)

    def start_fill(self, qid: int) -> QuestionnaireSummary:
        if self._get(qid).status is QuestionnaireStatus.FILLING:
            raise ApiError(409, "already_filling", "The fill job is already running.")
        self.store.set_questionnaire_status(qid, QuestionnaireStatus.FILLING)
        return _summary(self._get(qid))

    async def run_fill(self, qid: int) -> None:
        try:
            await self.pipeline.run_fill(qid)
        except Exception:  # the pipeline already stored status "failed" with the error
            log.exception("fill of questionnaire %s failed", qid)

    def review(self, qid: int, question_id: int, body: ReviewBody) -> ReviewResult:
        questionnaire = self._get(qid)
        stored = self.store.get_question(question_id)
        if stored is None or stored.questionnaire_id != qid:
            raise ApiError(404, "not_found", f"Question {question_id} not found.")
        if questionnaire.status is QuestionnaireStatus.FILLING:
            raise ApiError(409, "filling", "The questionnaire is still filling.")
        prev = stored.answer
        if stored.question.prefilled or (prev and prev.status is AnswerStatus.PREFILLED):
            raise ApiError(409, "prefilled", "The question was already answered in the upload.")

        if isinstance(body, EditBody):
            validate_values(stored.question.targets, body.values)
            answer = Answer(
                values=body.values,
                confidence=prev.confidence if prev else 0.0,
                rationale=prev.rationale if prev else "Entered by the reviewer.",
                status=AnswerStatus.EDITED,
                review_reasons=prev.review_reasons if prev else [],
                cited_ids=prev.cited_ids if prev else [],
                raw_response=prev.raw_response if prev else None,
            )
        else:
            if prev is None:
                raise ApiError(409, "not_answered", "The question has no answer to approve.")
            if not any(v not in (None, "") for v in prev.values.values()):
                raise ApiError(422, "empty_answer", "The answer is empty (no KB evidence); edit it instead.")
            answer = prev.model_copy(update={"status": AnswerStatus.APPROVED})
        self.store.save_answer(stored.id, answer)
        self._refresh_status(qid)
        updated = self.store.get_question(stored.id)
        return ReviewResult(question=self._views([updated])[0], questionnaire=_summary(self._get(qid)))

    def download(self, qid: int) -> Download:
        questionnaire = self._get(qid)
        if questionnaire.status is QuestionnaireStatus.FILLING:
            pending = [s.id for s in self.store.list_questions(qid) if _pending(s)]
            raise ApiError(409, "pending_review", "The questionnaire is still filling.", question_ids=pending)
        try:
            export = self.pipeline.export(qid)
        except NotFound as e:
            raise ApiError(404, "not_found", f"Questionnaire {qid} not found.") from e
        except PendingReview as e:
            raise ApiError(409, "pending_review", "Some answers still need review.",
                           question_ids=e.question_ids) from e
        except ExportFailed as e:
            if e.report is not None:
                raise ApiError(500, "verify_failed", "The output differs outside the target cells.",
                               report=e.report.model_dump()) from e
            raise ApiError(500, "write_failed", str(e)) from e
        return Download(filename=export.filename, content=export.data, changed_parts=export.report.changed_parts)

    def recover_interrupted(self) -> int:
        stuck = self.store.list_questionnaires_by_status(QuestionnaireStatus.FILLING)
        for q in stuck:
            self.store.set_questionnaire_status(q.id, QuestionnaireStatus.FAILED, error="interrupted")
        if stuck:
            log.warning("marked %d interrupted fill(s) as failed", len(stuck))
        return len(stuck)

    # ---- KB -------------------------------------------------------------------------------

    def list_kb(self) -> KbList:
        return self.kb.list_kb()

    async def ingest_kb(self) -> IngestResult:
        return await self.kb.ingest_kb()

    # ---- internals ------------------------------------------------------------------------

    def _get(self, qid: int) -> Questionnaire:
        questionnaire = self.store.get_questionnaire(qid)
        if questionnaire is None:
            raise ApiError(404, "not_found", f"Questionnaire {qid} not found.")
        return questionnaire

    def _refresh_status(self, qid: int) -> None:
        """After a review: in_review <-> ready. `filling` and `failed` are left to the fill job."""
        current = self._get(qid).status
        if current not in (QuestionnaireStatus.IN_REVIEW, QuestionnaireStatus.READY):
            return
        pending = any(_pending(s) for s in self.store.list_questions(qid))
        status = QuestionnaireStatus.IN_REVIEW if pending else QuestionnaireStatus.READY
        if status is not current:
            self.store.set_questionnaire_status(qid, status)

    def _views(self, stored: list[StoredQuestion]) -> list[QuestionView]:
        cited = sorted({i for s in stored if s.answer for i in s.answer.cited_ids})
        entries = {e.id: e for e in self.store.list_kb_entries(cited)} if cited else {}
        views = []
        for s in stored:
            q, a = s.question, s.answer
            answer = None
            if a is not None:
                answer = AnswerView(
                    # contract: a prefilled answer has no values of its own; they are in prefilled_values
                    values={} if a.status is AnswerStatus.PREFILLED else a.values,
                    confidence=a.confidence,
                    rationale=a.rationale or "",
                    status=a.status.value,
                    review_reasons=[r.value for r in a.review_reasons],
                    citations=[
                        Citation(id=e.id, question=e.question, answer=e.answer, source=e.source)
                        for i in a.cited_ids
                        if (e := entries.get(i)) is not None
                    ],
                    updated_at=datetime.fromisoformat(a.updated_at),
                )
            views.append(
                QuestionView(
                    id=s.id, key=q.id, sheet=q.sheet, row=q.row, text=q.text, context=q.context,
                    targets=[TargetView(**t.model_dump(mode="json")) for t in q.targets],
                    answer=answer, prefilled_values=q.prefilled_values,
                )
            )
        return views


def _pending(s: StoredQuestion) -> bool:
    return not s.question.prefilled and (s.answer is None or s.answer.status is AnswerStatus.NEEDS_REVIEW)


def _summary(q: Questionnaire) -> QuestionnaireSummary:
    return QuestionnaireSummary(
        id=q.id,
        filename=q.filename,
        status=q.status.value,
        created_at=datetime.fromisoformat(q.created_at),
        confidence_threshold=q.threshold,
        counts=Counts(**q.counts.model_dump()),
        error=q.error,
    )


def validate_values(targets: list[Target], values: dict[str, int | str]) -> None:
    """A reviewer's edit must give a valid value for every target cell and nothing else."""
    by_cell = {t.cell: t for t in targets}
    errors = [{"cell": c, "reason": "not_a_target"} for c in values if c not in by_cell]
    errors += [{"cell": c, "reason": "missing"} for c in by_cell if c not in values]
    for cell, value in values.items():
        t = by_cell.get(cell)
        if t is None:
            continue
        if t.kind is TargetKind.RATING:
            scale = t.options or [str(v) for v in range(RATING_MIN, RATING_MAX + 1)]
            if not (isinstance(value, int) and not isinstance(value, bool) and str(value) in scale):
                errors.append({"cell": cell, "reason": "invalid_rating"})
        elif not isinstance(value, str):
            errors.append({"cell": cell, "reason": "not_text"})
        elif not value.strip():
            errors.append({"cell": cell, "reason": "empty"})
        elif t.kind is TargetKind.CHOICE and value not in (t.options or []):
            errors.append({"cell": cell, "reason": "invalid_choice"})
        elif t.max_len is not None and len(value) > t.max_len:
            errors.append({"cell": cell, "reason": "too_long"})
    if errors:
        raise ApiError(422, "invalid_value", "Some values are not valid for their cells.", errors=errors)
