# qfill web API contract

The JSON API lives under `/api` and is served by FastAPI at `src/qfill/web/app.py`. The UI pages are thin Jinja views built on the same service layer (see [Pages](#pages)).
Model names (`Question`, `Target`, `Answer`, `VerifyReport`) refer to the pydantic models in `xlsx/models.py` and `answer.py`.

## Conventions
- All bodies are JSON, except uploads (multipart) and downloads (xlsx).
- IDs are integers taken from SQLite. `question_id` is the DB id, not the `Sheet!row` key.
- Errors have this shape: `{"detail": {"code": "<snake_case>", "message": "<human text>", ...extra}}`.
- Timestamps are ISO 8601 UTC.

## Types

```jsonc
// QuestionnaireStatus
"filling" | "in_review" | "ready" | "failed"
// filling: the LLM is still answering in the background
// in_review: at least one answer has status needs_review
// ready: no answer has status needs_review; download is allowed
// failed: the fill job errored, or the server restarted mid-fill (error = "interrupted"); re-run with POST …/fill

// QuestionnaireSummary
{
  "id": 1,
  "filename": "empty-questionnaire-piedpiper.xlsx",
  "status": "in_review",
  "created_at": "2026-12-14T17:00:00Z",
  "confidence_threshold": 0.75,     // saved when the questionnaire is created; below it → needs_review
  "counts": { "total": 12, "answered": 12, "needs_review": 3, "approved": 9, "prefilled": 0 },
  "error": null
}

// QuestionView: a Question plus its Answer and the KB entries it cites
{
  "id": 7,
  "key": "SaaS Questionnaire!13",
  "sheet": "SaaS Questionnaire",
  "row": 13,
  "text": "Data at rest (includes backups)",
  "context": { "Category": "Data Security", "Item": "Data Encryption" },
  "targets": [
    { "cell": "G13", "kind": "rating", "options": ["1", "2", "3", "4", "5"],
      "labels": { "1": "Does not meet Criter", "5": "Completely meets criteria" /* …all 5 */ }, "max_len": null },
    { "cell": "I13", "kind": "text", "options": null, "labels": null, "max_len": null }
  ],                                // kind: text | choice | rating
  "answer": {                       // null while not answered yet
    "values": { "G13": 5, "I13": "All data at rest, including backups, is encrypted…" },  // rating → int, else string
    "confidence": 0.92,             // one per question (0–1), shared by all its targets
    "rationale": "Exact match in KB",
    "status": "auto_approved",      // auto_approved | needs_review | approved | edited | prefilled
    "review_reasons": [],           // low_confidence | no_citation | no_evidence | invalid_choice | invalid_rating | too_long | model_error
    "citations": [
      { "id": 1, "question": "Data Security / Data Encryption / Data at rest…",
        "answer": "All data at rest…", "source": "completed-questionnaire-piedpiper-v4.xlsx!SaaS Questionnaire!I13" }
    ],
    "updated_at": "2026-12-14T17:01:00Z"
  },
  "prefilled_values": {}            // answer cells already filled in the upload: cell -> value; kept as-is, used as LLM context
}
// no_evidence: values are {} and confidence is 0. The reviewer must edit; approve is rejected.
// prefilled: every answer cell was already filled. answer.values = {}, targets = [], never sent to the LLM.
```

## Endpoints

### `GET /api/questionnaires`
List all questionnaires, newest first.
- `200` → `{ "items": [QuestionnaireSummary] }`

### `POST /api/questionnaires`
Upload an empty questionnaire. The file is parsed synchronously (deterministic and fast), then the fill job starts in the background.
- Body: `multipart/form-data`, field `file` (.xlsx)
- `201` → `QuestionnaireSummary` (`status: "filling"`)
- `400 invalid_file`: the file is not a readable .xlsx
- `413 file_too_large`: the file is over `QFILL_MAX_UPLOAD_MB` (default 10). Extra field: `max_bytes`
- `422 unsupported_layout`: the layout analysis found no fillable question table, or its mapping does not fit the workbook. Extra field: `problems: [str]`
- `422 no_questions`: the header was found but no question rows. Extra field: `problems: [str]`
- `502 layout_analysis_failed`: the Claude layout analysis call failed (API error, refusal, no structured output)

### `GET /api/questionnaires/{id}`
Return the full questionnaire for the review page. The UI polls this every 2 s while `status == "filling"`.
- Query parameters (optional):
  - `status=needs_review`: return only the questions with that status
  - `sort=confidence`: sort by confidence, lowest first
- `200` → `QuestionnaireSummary & { "questions": [QuestionView] }`, with questions in sheet then row order by default
- `404 not_found`

### `POST /api/questionnaires/{id}/fill`
Re-run the fill job. It is also the recovery path for `failed` (incl. `interrupted`). It only touches answers that are `null` or `needs_review`, so human `approved`/`edited` answers are never overwritten.
- `202` → `QuestionnaireSummary` (`status: "filling"`)
- `404 not_found`
- `409 already_filling`

### `PATCH /api/questionnaires/{id}/questions/{question_id}/answer`
Human review: approve the suggested answer or replace it.
- Body, one of:
  - `{ "action": "approve" }` → sets status to `approved`
  - `{ "action": "edit", "values": { "<cell>": "<value>" } }` → sets status to `edited`. `values` must cover every target of the question.
- `200` → `{ "question": QuestionView, "questionnaire": QuestionnaireSummary }`. The UI uses the summary to update its counts and to enable download once the status is `ready`.
- `404 not_found`
- `409 not_answered`: approving while `answer` is `null`
- `409 prefilled`: the question was pre-filled in the upload and is not editable here
- `422 empty_answer`: approving an answer whose values are empty (`no_evidence`); use `edit`
- `409 filling`: the questionnaire is still filling
- `422 invalid_value`: the cell is not a target, a target is missing, a choice is not in `options`, a rating is not an int on the target's scale (1 to 5), the text is empty, or it is longer than `max_len`. Extra field: `errors: [{cell, reason}]` (`not_a_target`, `missing`, `invalid_choice`, `invalid_rating`, `not_text`, `empty`, `too_long`)
- An approved or edited answer keeps its original model `confidence` (for auditing) and no longer counts toward `needs_review`.

### `GET /api/questionnaires/{id}/download`
Write the filled workbook from `approved`, `edited` and `auto_approved` answers, then run the verifier.
- `200` → `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, with `Content-Disposition: attachment; filename="<stem>-filled.xlsx"` and `X-Verify-Changed-Parts: xl/worksheets/sheet2.xml,xl/workbook.xml`
- `404 not_found`
- `409 pending_review`: some answers are still `needs_review` or unanswered. Extra field: `question_ids: [int]`
- `500 verify_failed`: the output differs outside the target cells. Extra field: `report: VerifyReport`. The file is not served.
- `500 write_failed`: an answer could not be written into its cell (the writer refused it). The file is not served.

### `GET /api/kb`
List the ingested KB sources.
- `200` → `{ "documents": [{ "id": 1, "filename": "completed-questionnaire-piedpiper-v4.xlsx", "sha256": "…", "entries": 12, "ingested_at": "…" }] }`

### `POST /api/kb/ingest`
Ingest everything in `kb/`. It is idempotent by file hash.
- `200` → `{ "ingested": ["…xlsx"], "skipped": ["…xlsx"], "entries_total": 12 }`
- `422 unsupported_layout`: same shape as for upload, plus `file`
- `502 layout_analysis_failed`: same as for upload

## Pages
Server-rendered with Jinja (`src/qfill/web/templates/`). Pages use plain `fetch` calls to the API above, with no build step.

| Route | Shows | Uses |
|---|---|---|
| `GET /` | Questionnaires table (name, status, counts, download link), upload form, KB panel with an "Ingest" button | `GET/POST /api/questionnaires`, `GET /api/kb`, `POST /api/kb/ingest` |
| `GET /questionnaires/{id}` | One row per question: context, question, answer, confidence (badge, red below the threshold), citations, review reasons. `needs_review` rows are highlighted and editable: a dropdown for `choice`, a 1–5 select with labels for `rating`, and a textarea for `text`. Filter: all / needs review; sort by confidence. | `GET /api/questionnaires/{id}`, `PATCH …/answer`, `POST …/fill`, `GET …/download` |
