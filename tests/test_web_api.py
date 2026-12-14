"""API contract tests (docs/api-contract.md) against the real service: pipeline + SQLite store, with
offline stand-ins for Claude (fixture layout mappings, KB-echo answerer)."""

import asyncio
import io

import openpyxl
import pytest
from fastapi.testclient import TestClient
from web_helpers import KB_FILE, PIEDPIPER, SAMPLE, KbEchoAnswerer, make_client, make_service, upload

from qfill.pipeline import ExportFailed
from qfill.store import QuestionnaireStatus
from qfill.xlsx.models import AnswerColumn, LayoutMapping, SheetLayout
from qfill.xlsx.verify import VerifyReport


@pytest.fixture
def service(tmp_path):
    return make_service(tmp_path)


@pytest.fixture
def client(service) -> TestClient:
    return make_client(service)


def detail(client, qid, **params) -> dict:
    r = client.get(f"/api/questionnaires/{qid}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def patch(client, qid, question_id, body):
    return client.patch(f"/api/questionnaires/{qid}/questions/{question_id}/answer", json=body)


def workbook(content: bytes):
    return openpyxl.load_workbook(io.BytesIO(content))


def test_upload_returns_filling_then_fill_completes(client):
    client.post("/api/kb/ingest")
    created = upload(client, PIEDPIPER)
    assert created["status"] == "filling" and created["confidence_threshold"] == 0.75
    assert created["counts"] == {"total": 12, "answered": 0, "needs_review": 0, "approved": 0, "prefilled": 0}

    d = detail(client, created["id"])  # the background fill ran inside the TestClient request
    assert d["status"] == "ready"
    assert d["counts"] == {"total": 12, "answered": 12, "needs_review": 0, "approved": 12, "prefilled": 0}
    q = d["questions"][0]
    assert q["key"] == "SaaS Questionnaire!13" and q["context"]
    assert [t["cell"] for t in q["targets"]] == ["G13", "I13"]
    assert q["targets"][0]["labels"]["5"] == "Completely meets criteria"
    assert q["answer"]["values"]["G13"] == 4 and q["answer"]["status"] == "auto_approved"
    (citation,) = q["answer"]["citations"]
    assert citation["source"].startswith(f"{KB_FILE.name}!SaaS Questionnaire!")


def test_list_is_newest_first(client):
    a, b = upload(client, PIEDPIPER), upload(client, SAMPLE)
    assert [q["id"] for q in client.get("/api/questionnaires").json()["items"]] == [b["id"], a["id"]]


def test_upload_errors(client):
    r = client.post("/api/questionnaires", files={"file": ("x.xlsx", b"not a zip")})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_file"

    wb = openpyxl.Workbook()
    wb.active["A1"] = "Just some notes"
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post("/api/questionnaires", files={"file": ("notes.xlsx", buf.getvalue())})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "unsupported_layout" and r.json()["detail"]["problems"]
    assert client.get("/api/questionnaires").json()["items"] == []


def test_header_without_question_rows_is_no_questions(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.title = "Q"
    wb.active.append(["Question", "Answer"])
    wb.active["C3"] = "a note below the empty table"
    buf = io.BytesIO()
    wb.save(buf)

    class HeaderOnly:
        async def analyse(self, book):
            layout = SheetLayout(sheet="Q", is_questionnaire=True, note="", header_row=1, question_column="A",
                                 answer_columns=[AnswerColumn(column="B", kind="text")])
            return LayoutMapping(sheets=[layout])

    service = make_service(tmp_path)
    service.pipeline.layout_analyser = HeaderOnly()
    r = make_client(service).post("/api/questionnaires", files={"file": ("q.xlsx", buf.getvalue())})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "no_questions"


def test_without_kb_everything_is_no_evidence_and_download_is_blocked(client):
    qid = upload(client, SAMPLE)["id"]
    d = detail(client, qid)
    assert d["status"] == "in_review" and d["counts"]["needs_review"] == 10
    for q in d["questions"]:  # D9: no evidence -> empty values, confidence 0
        assert q["answer"]["review_reasons"] == ["no_evidence"]
        assert q["answer"]["values"] == {} and q["answer"]["confidence"] == 0

    r = client.get(f"/api/questionnaires/{qid}/download")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pending_review"
    assert sorted(r.json()["detail"]["question_ids"]) == sorted(q["id"] for q in d["questions"])


def test_filter_and_sort(tmp_path):
    client = make_client(make_service(tmp_path, KbEchoAnswerer(doubtful_rows={14, 20})))
    client.post("/api/kb/ingest")
    qid = upload(client, PIEDPIPER)["id"]
    assert detail(client, qid)["status"] == "in_review"
    needs = detail(client, qid, status="needs_review")["questions"]
    assert [q["row"] for q in needs] == [14, 20]
    assert all(q["answer"]["review_reasons"] == ["low_confidence"] for q in needs)
    confs = [q["answer"]["confidence"] for q in detail(client, qid, sort="confidence")["questions"]]
    assert confs == sorted(confs) and confs[0] == 0.4


def test_review_edit_then_download_writes_the_workbook(client):
    qid = upload(client, SAMPLE)["id"]
    questions = detail(client, qid)["questions"]
    first, rest = questions[0], questions[1:]
    b, c = (t["cell"] for t in first["targets"])

    bad = patch(client, qid, first["id"], {"action": "edit", "values": {b: "Maybe", "Z1": "x"}})
    assert bad.status_code == 422
    assert {(e["cell"], e["reason"]) for e in bad.json()["detail"]["errors"]} == {
        (b, "invalid_choice"), ("Z1", "not_a_target"), (c, "missing")}

    option = first["targets"][0]["options"][0]
    ok = patch(client, qid, first["id"], {"action": "edit", "values": {b: option, c: "Yes, documented."}})
    assert ok.status_code == 200
    assert ok.json()["question"]["answer"]["status"] == "edited"
    assert ok.json()["questionnaire"]["counts"]["needs_review"] == 9

    # no_evidence answers are empty: approving is rejected, they must be edited
    r = patch(client, qid, rest[0]["id"], {"action": "approve"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "empty_answer"
    for q in rest:
        cb, cc = (t["cell"] for t in q["targets"])
        r = patch(client, qid, q["id"], {"action": "edit", "values": {cb: q["targets"][0]["options"][-1], cc: "N/A."}})
        assert r.status_code == 200
    assert r.json()["questionnaire"]["status"] == "ready"

    d = client.get(f"/api/questionnaires/{qid}/download")
    assert d.status_code == 200
    assert d.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert 'filename="sample-questionnaire-empty_v4-filled.xlsx"' in d.headers["content-disposition"]
    assert "xl/workbook.xml" in d.headers["x-verify-changed-parts"].split(",")
    ws = workbook(d.content)[first["sheet"]]
    assert ws[b].value == option and ws[c].value == "Yes, documented."


def test_approve_low_confidence_then_download(tmp_path):
    client = make_client(make_service(tmp_path, KbEchoAnswerer(doubtful_rows={13})))
    client.post("/api/kb/ingest")
    qid = upload(client, PIEDPIPER)["id"]
    (doubtful,) = detail(client, qid, status="needs_review")["questions"]
    assert client.get(f"/api/questionnaires/{qid}/download").json()["detail"]["question_ids"] == [doubtful["id"]]

    r = patch(client, qid, doubtful["id"], {"action": "approve"})
    assert r.status_code == 200 and r.json()["question"]["answer"]["status"] == "approved"
    assert r.json()["question"]["answer"]["confidence"] == 0.4  # kept for auditing
    assert r.json()["questionnaire"]["status"] == "ready"

    d = client.get(f"/api/questionnaires/{qid}/download")
    assert d.status_code == 200
    ws = workbook(d.content)["SaaS Questionnaire"]
    assert ws["G13"].value == 4 and ws["I13"].value == doubtful["answer"]["values"]["I13"]


def test_rating_must_be_on_the_scale(client):
    qid = upload(client, PIEDPIPER)["id"]
    q = detail(client, qid)["questions"][0]
    for bad in (6, 0, "5"):
        r = patch(client, qid, q["id"], {"action": "edit", "values": {"G13": bad, "I13": "x"}})
        assert r.status_code == 422 and r.json()["detail"]["errors"] == [{"cell": "G13", "reason": "invalid_rating"}]


def test_not_found_and_bad_body(client):
    r = client.get("/api/questionnaires/999")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    a, b = upload(client, PIEDPIPER), upload(client, SAMPLE)
    other = detail(client, b["id"])["questions"][0]["id"]
    assert patch(client, a["id"], other, {"action": "approve"}).status_code == 404
    r = patch(client, a["id"], 1, {"action": "nope"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_request"


def test_refill_keeps_human_answers(client):
    qid = upload(client, SAMPLE)["id"]
    q = detail(client, qid)["questions"][0]
    b, c = (t["cell"] for t in q["targets"])
    values = {b: q["targets"][0]["options"][0], c: "Yes."}
    assert patch(client, qid, q["id"], {"action": "edit", "values": values}).status_code == 200

    client.post("/api/kb/ingest")
    r = client.post(f"/api/questionnaires/{qid}/fill")
    assert r.status_code == 202 and r.json()["status"] == "filling"
    after = detail(client, qid)["questions"][0]
    assert after["answer"]["status"] == "edited" and after["answer"]["values"] == values


def test_filling_blocks_review_refill_and_download(client, service):
    qid = upload(client, SAMPLE)["id"]
    q = detail(client, qid)["questions"][0]
    service.store.set_questionnaire_status(qid, QuestionnaireStatus.FILLING)

    r = patch(client, qid, q["id"], {"action": "approve"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "filling"
    r = client.post(f"/api/questionnaires/{qid}/fill")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_filling"
    r = client.get(f"/api/questionnaires/{qid}/download")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pending_review"


def test_approve_unanswered_is_409(client, service):
    qid = upload(client, SAMPLE)["id"]
    q = detail(client, qid)["questions"][0]
    with service.store._tx() as conn:  # simulate a question the fill never reached
        conn.execute("DELETE FROM answers WHERE question_id = ?", (q["id"],))
    r = patch(client, qid, q["id"], {"action": "approve"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_answered"


def test_prefilled_answers_are_kept_and_locked(client):
    qid = upload(client, KB_FILE)["id"]
    d = detail(client, qid)
    assert d["status"] == "ready"
    assert d["counts"] == {"total": 12, "answered": 12, "needs_review": 0, "approved": 0, "prefilled": 12}
    q = d["questions"][0]
    assert q["targets"] == [] and q["answer"]["status"] == "prefilled" and q["answer"]["values"] == {}
    assert set(q["prefilled_values"]) == {"G13", "I13"}

    for body in ({"action": "approve"}, {"action": "edit", "values": {}}):
        r = patch(client, qid, q["id"], body)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "prefilled"
    assert len(detail(client, qid, status="prefilled")["questions"]) == 12
    assert client.get(f"/api/questionnaires/{qid}/download").status_code == 200


def test_upload_over_cap_is_413(tmp_path):
    client = make_client(make_service(tmp_path), max_upload_bytes=1000)
    # rejected on Content-Length, before the multipart body is parsed
    r = client.post("/api/questionnaires", files={"file": ("big.xlsx", b"x" * 200_000)})
    assert r.status_code == 413
    assert r.json()["detail"]["code"] == "file_too_large" and r.json()["detail"]["max_bytes"] == 1000
    # within the multipart slack: caught by the endpoint's own size check
    r = client.post("/api/questionnaires", files={"file": ("big.xlsx", b"x" * 2000)})
    assert r.status_code == 413 and r.json()["detail"]["code"] == "file_too_large"
    assert client.get("/api/questionnaires").json()["items"] == []


def test_startup_recovers_interrupted_fill(tmp_path):
    service = make_service(tmp_path)
    qid = asyncio.run(service.create_questionnaire(PIEDPIPER.name, PIEDPIPER.read_bytes())).id  # never filled
    with make_client(service) as client:  # `with` runs the startup hook
        d = detail(client, qid)
        assert d["status"] == "failed" and d["error"] == "interrupted"
        r = client.post(f"/api/questionnaires/{qid}/fill")
        assert r.status_code == 202 and r.json()["status"] == "filling" and r.json()["error"] is None
        assert detail(client, qid)["status"] == "in_review"  # no KB ingested -> no_evidence


def test_export_failures_are_500(client, service, monkeypatch):
    client.post("/api/kb/ingest")
    qid = upload(client, PIEDPIPER)["id"]
    report = VerifyReport(ok=False, changed_parts=[], changed_cells=[], unexpected_diffs=["xl/styles.xml: byte 10"])

    def verify_fails(_):
        raise ExportFailed("verification failed", report)

    monkeypatch.setattr(service.pipeline, "export", verify_fails)
    r = client.get(f"/api/questionnaires/{qid}/download")
    assert r.status_code == 500 and r.json()["detail"]["code"] == "verify_failed"
    assert r.json()["detail"]["report"]["unexpected_diffs"] == ["xl/styles.xml: byte 10"]

    def write_fails(_):
        raise ExportFailed("cannot write answers: cell G13 is not empty")

    monkeypatch.setattr(service.pipeline, "export", write_fails)
    r = client.get(f"/api/questionnaires/{qid}/download")
    assert r.status_code == 500 and r.json()["detail"]["code"] == "write_failed"


def test_pages_render(client):
    assert "Questionnaires" in client.get("/").text
    qid = upload(client, PIEDPIPER)["id"]
    assert f"const QID = {qid};" in client.get(f"/questionnaires/{qid}").text
    assert client.get("/questionnaires/999").status_code == 404
