"""Real KB for the web layer: SQLite store + layout-analysis ingest (T9) behind the API schemas."""

from dataclasses import dataclass
from pathlib import Path

from anthropic import AnthropicError

from qfill.analyse import LayoutAnalyser, LayoutAnalysisError
from qfill.kb.ingest import KbLayoutError, ingest
from qfill.store import KbEntry, Store
from qfill.web.schemas import IngestResult, KbDocument, KbList
from qfill.web.service import ApiError


@dataclass
class StoreKb:
    store: Store
    kb_dir: Path
    analyser: LayoutAnalyser

    def list_kb(self) -> KbList:
        docs = self.store.list_kb_documents()
        return KbList(documents=[KbDocument(**d.model_dump()) for d in docs])

    async def ingest_kb(self) -> IngestResult:
        try:
            result = await ingest(self.store, self.kb_dir, self.analyser)
        except KbLayoutError as e:
            raise ApiError(
                422,
                "unsupported_layout",
                f"{e.filename}: the layout mapping does not fit the workbook.",
                file=e.filename,
                problems=e.problems,
            ) from e
        except (LayoutAnalysisError, AnthropicError) as e:
            raise ApiError(502, "layout_analysis_failed", f"Layout analysis failed: {e}") from e
        return IngestResult(**result.model_dump())

    def entries(self) -> list[KbEntry]:
        return self.store.list_kb_entries()
