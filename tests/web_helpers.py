"""The real web app (PipelineService) wired with offline stand-ins for the two Claude steps."""

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from qfill.analyse import StaticLayoutAnalyser
from qfill.answer import AnalyseResponse, AnswerOutcome
from qfill.config import Settings
from qfill.pipeline import Pipeline
from qfill.store import Store
from qfill.web.app import create_app
from qfill.web.kb import StoreKb
from qfill.web.live import PipelineService
from qfill.xlsx.models import LayoutMapping, TargetKind

ROOT = Path(__file__).resolve().parent.parent
LAYOUTS = ROOT / "tests/fixtures/layouts"
PIEDPIPER = ROOT / "templates/empty-questionnaire-piedpiper.xlsx"
SAMPLE = ROOT / "templates/sample-questionnaire-empty_v4.xlsx"
KB_FILE = ROOT / "kb/completed-questionnaire-piedpiper-v4.xlsx"


class FixtureLayouts:
    """Layout analysis from the saved fixture mappings, looked up by workbook hash (uploads are
    stored under their sha256); any other workbook gets an empty mapping (no questionnaire)."""

    def __init__(self) -> None:
        self.by_sha = {}
        for xlsx in (PIEDPIPER, SAMPLE, KB_FILE):
            sha = hashlib.sha256(xlsx.read_bytes()).hexdigest()
            self.by_sha[sha] = StaticLayoutAnalyser.from_file(LAYOUTS / f"{xlsx.stem}.json").mapping

    async def analyse(self, book) -> LayoutMapping:
        return self.by_sha.get(book.sha256, LayoutMapping(sheets=[]))


class KbEchoAnswerer:
    """Answers from the top KB hit with confidence 0.9 (0.4 for `doubtful_rows`); no hit -> no
    values (no_evidence)."""

    def __init__(self, doubtful_rows=()):
        self.doubtful_rows = set(doubtful_rows)

    async def answer(self, request) -> AnswerOutcome:
        q = request.question
        if not request.hits:
            return AnswerOutcome(response=AnalyseResponse(confidence=0.0, rationale="no evidence"))
        top = request.hits[0]
        fields = {}
        for t in q.targets:
            if t.kind is TargetKind.TEXT:
                fields["text"] = top.answer[: t.max_len or None]
            elif t.kind is TargetKind.RATING:
                fields["rating"] = 4
            else:
                fields["choice"] = t.options[0]
        confidence = 0.4 if q.row in self.doubtful_rows else 0.9
        response = AnalyseResponse(**fields, confidence=confidence, cited_ids=[top.id], rationale="top hit")
        return AnswerOutcome(response=response, raw_response={"fake": True})


def make_service(data_dir: Path, answerer=None, *, kb_dir: Path = ROOT / "kb") -> PipelineService:
    settings = Settings(data_dir=data_dir, llm_concurrency=2)
    store = Store(data_dir / "qfill.db")
    layouts = FixtureLayouts()
    pipeline = Pipeline(store, settings, layouts, answerer or KbEchoAnswerer())
    return PipelineService(pipeline, StoreKb(store, kb_dir, layouts))


def make_client(service: PipelineService, **kwargs) -> TestClient:
    return TestClient(create_app(service, **kwargs))


def upload(client: TestClient, path: Path) -> dict:
    with path.open("rb") as f:
        r = client.post("/api/questionnaires", files={"file": (path.name, f, "application/octet-stream")})
    assert r.status_code == 201, r.text
    return r.json()
