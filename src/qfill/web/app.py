"""FastAPI app: JSON API under /api (docs/api-contract.md) and two Jinja pages."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import BackgroundTasks, FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from qfill.config import Settings
from qfill.web.schemas import (
    IngestResult,
    KbList,
    QuestionnaireDetail,
    QuestionnaireList,
    QuestionnaireSummary,
    ReviewBody,
    ReviewResult,
)
from qfill.web.service import ApiError, QfillService

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
UPLOAD_PATH = "/api/questionnaires"
MULTIPART_SLACK = 64 * 1024  # boundaries and part headers around the file in the request body


def _too_large(max_bytes: int) -> ApiError:
    mb = max_bytes / (1024 * 1024)
    return ApiError(413, "file_too_large", f"The file is larger than {mb:g} MB.", max_bytes=max_bytes)


def create_app(service: QfillService, max_upload_bytes: int = Settings().max_upload_bytes) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        service.recover_interrupted()  # D12: a fill can't survive a restart
        yield

    app = FastAPI(title="qfill", lifespan=lifespan)

    @app.middleware("http")
    async def _reject_large_upload(request: Request, call_next):
        # Reject on Content-Length before the multipart body is read; the endpoint re-checks the
        # file itself for requests without the header (chunked).
        if request.method == "POST" and request.url.path == UPLOAD_PATH:
            length = request.headers.get("content-length", "")
            if length.isdigit() and int(length) > max_upload_bytes + MULTIPART_SLACK:
                exc = _too_large(max_upload_bytes)
                return JSONResponse({"detail": exc.detail()}, status_code=exc.status)
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail()}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e["loc"]), "reason": e["msg"]} for e in exc.errors()]
        return JSONResponse({"detail": {"code": "invalid_request", "message": "The request is not valid.",
                                        "errors": errors}}, status_code=422)

    # ---- API ------------------------------------------------------------------------------

    @app.get("/api/questionnaires")
    def list_questionnaires() -> QuestionnaireList:
        return service.list_questionnaires()

    @app.post(UPLOAD_PATH, status_code=201)
    async def upload(background: BackgroundTasks, file: Annotated[UploadFile, File()]) -> QuestionnaireSummary:
        content = await file.read(max_upload_bytes + 1)
        if len(content) > max_upload_bytes:
            raise _too_large(max_upload_bytes)
        summary = await service.create_questionnaire(file.filename or "questionnaire.xlsx", content)
        background.add_task(service.run_fill, summary.id)
        return summary

    @app.get("/api/questionnaires/{qid}")
    def get_questionnaire(
        qid: int,
        status: Annotated[
            Literal["auto_approved", "needs_review", "approved", "edited", "prefilled"] | None, Query()
        ] = None,
        sort: Annotated[Literal["confidence"] | None, Query()] = None,
    ) -> QuestionnaireDetail:
        return service.get_questionnaire(qid, status=status, sort=sort)

    @app.post("/api/questionnaires/{qid}/fill", status_code=202)
    def refill(qid: int, background: BackgroundTasks) -> QuestionnaireSummary:
        summary = service.start_fill(qid)
        background.add_task(service.run_fill, qid)
        return summary

    @app.patch("/api/questionnaires/{qid}/questions/{question_id}/answer")
    def review(qid: int, question_id: int, body: ReviewBody) -> ReviewResult:
        return service.review(qid, question_id, body)

    @app.get("/api/questionnaires/{qid}/download")
    def download(qid: int) -> Response:
        d = service.download(qid)
        return Response(d.content, media_type=XLSX_MEDIA_TYPE, headers={
            "Content-Disposition": f'attachment; filename="{d.filename}"',
            "X-Verify-Changed-Parts": ",".join(d.changed_parts),
        })

    @app.get("/api/kb")
    def list_kb() -> KbList:
        return service.list_kb()

    @app.post("/api/kb/ingest")
    async def ingest_kb() -> IngestResult:
        return await service.ingest_kb()

    # ---- pages ----------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, "index.html")

    @app.get("/questionnaires/{qid}", response_class=HTMLResponse, include_in_schema=False)
    def questionnaire_page(request: Request, qid: int) -> HTMLResponse:
        service.get_questionnaire(qid)  # 404 if missing
        return TEMPLATES.TemplateResponse(request, "questionnaire.html", {"qid": qid})

    return app


def default_app() -> FastAPI:
    """App factory for `uvicorn --factory` and `qfill serve`: the real pipeline on `<data_dir>/qfill.db`."""
    import os

    from qfill.analyse import default_layout_analyser
    from qfill.answer import default_answerer
    from qfill.pipeline import Pipeline
    from qfill.store import Store
    from qfill.web.kb import StoreKb
    from qfill.web.live import PipelineService

    settings = Settings.from_env()
    store = Store(settings.data_dir / "qfill.db")
    layout_analyser = default_layout_analyser(settings)
    pipeline = Pipeline(store, settings, layout_analyser, default_answerer(settings))
    kb = StoreKb(store, Path(os.environ.get("QFILL_KB_DIR", "kb")), layout_analyser)
    return create_app(PipelineService(pipeline, kb), settings.max_upload_bytes)
