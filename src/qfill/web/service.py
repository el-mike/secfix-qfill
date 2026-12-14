"""The service layer the web app talks to; implemented by `qfill.web.live.PipelineService`.
Methods that call Claude are async and run on the app's event loop."""

from typing import Any, Literal, Protocol

from qfill.web.schemas import (
    Download,
    IngestResult,
    KbList,
    QuestionnaireDetail,
    QuestionnaireList,
    QuestionnaireSummary,
    ReviewBody,
    ReviewResult,
)


class ApiError(Exception):
    """Rendered as `{"detail": {"code", "message", **extra}}` with `status`."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


class QfillService(Protocol):
    def list_questionnaires(self) -> QuestionnaireList: ...

    async def create_questionnaire(self, filename: str, content: bytes) -> QuestionnaireSummary:
        """Analyse and store the upload; the caller schedules `run_fill` in the background.
        Errors: 400 invalid_file, 422 unsupported_layout / no_questions, 502 layout_analysis_failed."""

    def get_questionnaire(
        self,
        qid: int,
        status: str | None = None,
        sort: Literal["confidence"] | None = None,
    ) -> QuestionnaireDetail: ...

    def start_fill(self, qid: int) -> QuestionnaireSummary:
        """Mark as filling (409 already_filling); the caller schedules `run_fill`."""

    async def run_fill(self, qid: int) -> None:
        """Answer every question whose answer is null or needs_review."""

    def review(self, qid: int, question_id: int, body: ReviewBody) -> ReviewResult:
        """Approve or edit. Errors: 404 not_found, 409 filling / not_answered / prefilled,
        422 empty_answer (approving a no_evidence answer) / invalid_value."""

    def download(self, qid: int) -> Download:
        """Write + verify. Errors: 409 pending_review (`question_ids`), 500 verify_failed (`report`),
        500 write_failed."""

    def recover_interrupted(self) -> int:
        """Startup hook (D12): set every questionnaire still `filling` to `failed` with error
        `interrupted`. Returns how many were recovered."""

    def list_kb(self) -> KbList: ...

    async def ingest_kb(self) -> IngestResult: ...
