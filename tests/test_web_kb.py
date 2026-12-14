"""KB endpoints on the real service: SQLite store + layout-analysis ingest (StoreKb)."""

import asyncio

from fastapi.testclient import TestClient
from web_helpers import KB_FILE, PIEDPIPER, FixtureLayouts, make_client, make_service, upload

from qfill.analyse import StaticLayoutAnalyser
from qfill.kb.ingest import ingest
from qfill.store import Store
from qfill.web.app import default_app
from qfill.xlsx.models import LayoutMapping


def test_ingest_writes_to_db_and_is_idempotent(tmp_path):
    service = make_service(tmp_path)
    client = make_client(service)
    assert client.get("/api/kb").json() == {"documents": []}

    first = client.post("/api/kb/ingest").json()
    assert first == {"ingested": [KB_FILE.name], "skipped": [], "entries_total": 12}
    second = client.post("/api/kb/ingest").json()
    assert second == {"ingested": [], "skipped": [KB_FILE.name], "entries_total": 12}

    (doc,) = client.get("/api/kb").json()["documents"]
    assert doc["filename"] == KB_FILE.name and doc["entries"] == 12
    assert service.store.count_kb_entries() == 12


def test_server_sees_kb_ingested_before_start(tmp_path):
    service = make_service(tmp_path)
    asyncio.run(ingest(service.store, KB_FILE.parent, FixtureLayouts()))  # e.g. `qfill ingest kb/`
    assert [d["entries"] for d in make_client(service).get("/api/kb").json()["documents"]] == [12]


def test_fill_cites_db_entries(tmp_path):
    service = make_service(tmp_path)
    client = make_client(service)
    client.post("/api/kb/ingest")
    qid = upload(client, PIEDPIPER)["id"]

    questions = client.get(f"/api/questionnaires/{qid}").json()["questions"]
    db_ids = {e.id for e in service.store.list_kb_entries()}
    citations = [c for q in questions for c in q["answer"]["citations"]]
    assert citations and {c["id"] for c in citations} <= db_ids
    assert all(c["source"].startswith(f"{KB_FILE.name}!") for c in citations)


def test_bad_layout_is_422(tmp_path):
    service = make_service(tmp_path)
    service.kb.analyser = StaticLayoutAnalyser(LayoutMapping(sheets=[]))
    r = make_client(service).post("/api/kb/ingest")
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "unsupported_layout" and detail["file"] == KB_FILE.name and detail["problems"]


def test_default_app_reads_db_in_data_dir(tmp_path, monkeypatch):
    with Store(tmp_path / "qfill.db") as s:
        asyncio.run(ingest(s, KB_FILE.parent, FixtureLayouts()))
    monkeypatch.setenv("QFILL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QFILL_KB_DIR", str(KB_FILE.parent))
    client = TestClient(default_app())
    assert [d["entries"] for d in client.get("/api/kb").json()["documents"]] == [12]
