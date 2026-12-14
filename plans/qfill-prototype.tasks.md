# Tasks: qfill prototype

Plan: `plans/qfill-prototype.md`

## T1. Add runtime deps and settings module
- [x] Status
- **Do:**
  - `pyproject.toml`: move `openpyxl` to runtime; add `fastapi`, `uvicorn`, `jinja2`, `python-multipart`; add `httpx` to dev.
  - `src/qfill/config.py`: `Settings` read from env (`ANTHROPIC_API_KEY`, `QFILL_MODEL`, `QFILL_CONFIDENCE_THRESHOLD`, `QFILL_LLM_CONCURRENCY`, `QFILL_MAX_UPLOAD_MB`, `QFILL_DATA_DIR=runs`).
- **Done when:** `uv sync` works. A test shows the defaults (`claude-sonnet-5-5`, 0.75, 5, 10) and an env override. The smoke tests still pass.
- **Depends on:** —
- **Size:** S

## T2. Build openpyxl workbook reader
- [x] Status
- **Do:** `src/qfill/xlsx/reader.py`, read-only (never saves). It exposes:
  - cell values and formulas
  - merged ranges
  - list DV options (resolving a range like `X5:AA5`)
  - custom `LTE(LEN(..),(N))` → `max_len`
  - hidden columns
  - sheet name → zip part path (via workbook rels)
- **Done when:** tests on `sample-questionnaire-empty_v4.xlsx` show:
  - B5:B9 have the 4 options
  - C has `max_len=4000`
  - E, O, P, Q are hidden
  - `access control` maps to `xl/worksheets/sheet2.xml`

  Pied Piper merges C13:C16 and D13:D14 are reported.
- **Depends on:** T1
- **Size:** M

## T3. Implement the analyse step: profile, Claude layout mapping, validated spec (D14)
- [x] Status
- **Do:**
  - `src/qfill/xlsx/profile.py`: deterministic workbook profile
  - `src/qfill/analyse.py`: `ClaudeLayoutAnalyser` (`beta.messages.parse` → `LayoutMapping`, cached per sha/model/prompt), `StaticLayoutAnalyser`, `analyse_workbook()`
  - `src/qfill/xlsx/spec.py`: `build_spec(book, mapping)` with validation (`LayoutError`)
  - no header keywords or template strings in code
- **Done when:**
  - Spec tests driven by fixture mappings pass: Pied Piper 12 questions with G (rating, key labels 1–5) + I (text) and Category/Item context; sample 10 questions with B (choice) + C (text, 4000).
  - Invalid mappings raise `LayoutError`.
  - Analyser tests with a fake client pass.
  - The opt-in live test (`QFILL_LIVE_TESTS=1`) gets the same columns from Claude.
- **Depends on:** T2
- **Size:** L

## T4. Add cell-level skip reasons, prefilled handling and `qfill parse`
- [x] Status
- **Do:**
  - `spec.py`:
    - cell-level `Skipped` reasons (`has_value`, `formula`)
    - `prefilled` questions and partial `prefilled_values` (D10)
  - `cli.py`: `qfill parse <xlsx> [--layout mapping.json]` prints the spec JSON. Without `--layout` it calls Claude, or reuses the cached mapping.
- **Done when:**
  - Parsing the KB file gives 12 `prefilled` questions, with cells skipped as `has_value`.
  - `qfill parse templates/… --layout tests/fixtures/layouts/….json` prints the spec. A bad mapping exits non-zero, listing the `LayoutError` problems.
- **Depends on:** T3
- **Size:** M

## T5. Implement byte-splice writer
- [x] Status
- **Do:** `src/qfill/xlsx/writer.py`:
  - builds the cell fragment (`inlineStr` + `xml:space="preserve"`, XML-escaped, illegal chars stripped; numeric `<v>` for ratings; `s` kept)
  - splices the exact `<c r=".." s=".."/>` bytes
  - splices `calcPr` → `fullCalcOnLoad="1"` (D4, D6)
  - rebuilds the zip from the original `ZipInfo` list
  - refuses any cell that isn't a spec target
- **Done when:**
  - Filling both templates gives files that openpyxl reads back with the written values.
  - Two runs give identical bytes.
  - The splice raises on a missing cell, a non-empty cell and a non-target cell.
- **Depends on:** T4
- **Size:** M

## T6. Implement verifier
- [x] Status
- **Do:** `src/qfill/xlsx/verify.py` returns a `VerifyReport`:
  - untouched parts must be byte-equal
  - patched parts are reverse-spliced, then must be byte-equal
- **Done when:**
  - The verifier passes on both filled templates, and `changed_parts` = sheet parts + `xl/workbook.xml`.
  - A tampered output (one extra byte changed elsewhere) fails with an `unexpected_diffs` entry.
  - A test fills prefilled questions and checks their cells are byte-identical.
- **Depends on:** T5
- **Size:** S

## T7. Add LibreOffice recalc test (D4)
- [x] Status
- **Do:** in `tests/test_recalc.py`:
  - fill the sample and convert it with `soffice --headless --convert-to xlsx` into a tmp dir
  - read the result with `data_only=True`
  - skip the test if `soffice` is missing
- **Done when:** Summary `C8` equals the number of `access control` questions answered with a Response (B). `C9`/`C10` aren't asserted.
- **Depends on:** T6
- **Size:** S

## T8. Create SQLite store
- [x] Status
- **Do:** `src/qfill/store.py`:
  - schema created on open (`kb_documents`, `kb_entries` + FTS5 table, `questionnaires(threshold, status, error)`, `questions`, `answers(values, confidence, status, review_reasons, raw_response, cited_ids)`)
  - typed accessors returning pydantic models
- **Done when:** tests on a tmp DB round-trip a questionnaire with its questions and answers, and update counts and status. The FTS5 table is queryable.
- **Depends on:** T4
- **Size:** M

## T9. Implement KB ingest, search and `qfill ingest`
- [x] Status
- **Do:**
  - `src/qfill/kb/ingest.py`: analyse step (cached mapping) in read-answers mode → entries `(question + context, answer, source cell)`; idempotent by file sha256.
  - `search(question, k=5)`, with the tokenized quoted-`OR` FTS5 query (D8).
  - `cli.py`: `qfill ingest [dir]`.
- **Done when:**
  - `qfill ingest kb/` stores 12 entries; re-running adds 0.
  - Query-builder tests: questions containing `/ ( ' > ?` return hits with no FTS5 error.
  - "Data at rest (includes backups)" ranks the matching entry first.
- **Depends on:** T8
- **Size:** M

## T10. Implement confidence/review policy
- [x] Status
- **Do:** pure function `review(response, question, threshold) -> (status, reasons)` in `src/qfill/policy.py`, covering `low_confidence`, `no_citation`, `no_evidence` (confidence forced to 0), `invalid_choice`, `invalid_rating` and `too_long` (D9).
- **Done when:** a table test covers each reason, an `auto_approved` case and combined reasons.
- **Depends on:** T3
- **Size:** S

## T11. Implement Claude answer generation
- [x] Status
- **Do:** `src/qfill/answer.py`:
  - `AnalyseRequest`/`AnalyseResponse`
  - a per-question forced tool schema (`choice` enum, `rating` 1–5, the fields required depend on the targets)
  - a prompt with KB hits, rating labels, `prefilled_values` and the no-evidence instruction
  - `AsyncAnthropic(max_retries=3)`, a semaphore (`QFILL_LLM_CONCURRENCY`) and prompt caching on the system prompt and tool (D11)
  - the client is injectable
- **Done when:** fake-client tests show:
  - the schema matches the targets
  - at most N calls run at once
  - the raw response is returned
  - malformed tool output becomes `needs_review` instead of crashing
- **Depends on:** T9, T10
- **Size:** M

## T12. Wire fill pipeline and `qfill fill`
- [x] Status
- **Do:**
  - `src/qfill/pipeline.py`:
    - `create_questionnaire(file)`: parse, then store with the threshold snapshot
    - `run_fill(id)`: only `null`/`needs_review` answers; questionnaire status → `in_review`/`ready`/`failed`
    - `export(id)`: write + verify
  - `cli.py`: `qfill fill <xlsx> -o out.xlsx`.
- **Done when:** a pipeline test with a fake LLM goes from the Pied Piper template to a filled output that the verifier passes. A re-run keeps `approved`/`edited` answers. `qfill fill` with a real key produces a file.
- **Depends on:** T6, T11
- **Size:** M
- **(gap — not in plan):** `qfill fill` with pending reviews. Proposed: write nothing, list the pending questions, exit 1 (mirrors D5).

## T13. Add FastAPI app: questionnaires list, upload, detail
- [x] Status
- **Progress (`feat/web-ui`):** done on the real pipeline: `web/live.py` `PipelineService` (T12 `Pipeline` + store) behind the `QfillService` interface; `default_app()` wires it with the Claude layout analyser and answerer. Async endpoints where Claude is called; 413 cap, 400/422 (`unsupported_layout`/`no_questions`, with `problems`), 502 `layout_analysis_failed`, startup recovery of stored `filling` questionnaires. Tests: `tests/test_web_api.py` (real service, fixture layouts + fake answerer).
- **Do:** `src/qfill/web/app.py`:
  - `GET/POST /api/questionnaires` and `GET /api/questionnaires/{id}` (`status`/`sort` filters)
  - fill runs as a background task
  - 10 MB cap → `413 file_too_large`; `400 invalid_file`; `422 unsupported_layout`/`no_questions`
  - error shape `{"detail": {"code", "message"}}`
  - a startup hook sets `filling` → `failed`/`interrupted` (D12)
  - `qfill serve`
- **Done when:** TestClient tests cover upload → `filling` → `in_review`, the 413, 400 and 422 errors, and startup recovery. Responses match `docs/api-contract.md`.
- **Depends on:** T12
- **Size:** M

## T14. Add review, re-fill and download endpoints
- [x] Status
- **Progress (`feat/web-ui`):** done on the real pipeline: review with validation and every contract status code, `in_review`/`ready` refreshed after each review, download = `Pipeline.export` (write + verify) with `409 pending_review`, `500 verify_failed`/`write_failed`, `X-Verify-Changed-Parts`. Tests download and read back the filled workbook.
- **Do:**
  - `PATCH …/questions/{qid}/answer` (approve/edit with validation; `409 not_answered`/`prefilled`/`filling`; `422 invalid_value`/`empty_answer`)
  - `POST …/fill` (`202`; `409 already_filling`)
  - `GET …/download`: `409 pending_review` with `question_ids`; `500 verify_failed` with the report; `X-Verify-Changed-Parts` header
- **Done when:** API tests cover each status code in the contract. Approving every pending answer enables a download that the verifier passes.
- **Depends on:** T13
- **Size:** M

## T15. Add KB endpoints
- [x] Status
- **Progress (`feat/web-ui`):** both endpoints use the real store + T9 ingest (`web/kb.py` `StoreKb`, used by `web/live.py` `PipelineService`). `qfill serve` opens `<data_dir>/qfill.db`. Tests: `tests/test_web_kb.py`.
- **Do:** `GET /api/kb` and `POST /api/kb/ingest` in `web/app.py`.
- **Done when:** API test: ingest returns `ingested`/`skipped`/`entries_total`, the list shows 12 entries, and a second ingest skips the file.
- **Depends on:** T13
- **Size:** S

## T16. Build Jinja pages
- [~] Status
- **Progress (`feat/web-ui`):** pages built and render-tested; pre-filled cells read-only, "Pre-filled" filter, Approve disabled on answers with no values (`no_evidence`/`model_error`). Still to do: the manual browser check (`uv run qfill serve`).
- **Do:** in `src/qfill/web/templates/`:
  - `index.html`: questionnaires table, upload form, KB panel with an Ingest button
  - `questionnaire.html`:
    - rows show context, question, answer, a confidence badge (red below the threshold), citations and reasons
    - `needs_review` rows can be edited: choice dropdown, rating 1–5 select with labels, textarea
    - "needs review" filter, sort by confidence, re-run and download buttons
    - polling while `filling`
  - pages use plain `fetch` calls to the API
- **Done when:** manual test in the browser: upload the Pied Piper template, see the confidences, edit and approve the pending rows, then download. The download button is disabled until the status is `ready`.
- **Depends on:** T14, T15
- **Size:** M

## T17. Run real end-to-end check on both templates
- [ ] Status
- **Do:** with a real `ANTHROPIC_API_KEY`, ingest `kb/`, then fill both templates through the UI and review them.
- **Done when:**
  - Both downloads open in Excel/LibreOffice with styles, merges, dropdowns and drawings intact.
  - The sample shows many `needs_review` / `no_evidence` rows.
  - `uv run pytest` is green offline.
- **Depends on:** T16
- **Size:** S

## Parallel groups (waves)
Tasks in the same wave can run in parallel. A wave starts only after the waves it depends on are done.

| Wave | Tasks | Waits for |
|---|---|---|
| 1 | T1 | — |
| 2 | T2 | T1 |
| 3 | T3 | T2 |
| 4 | T4 ∥ T10 | T3 |
| 5 | T5 ∥ T8 | T4 |
| 6 | T6 ∥ T9 | T5 / T8 |
| 7 | T7 ∥ T11 | T6 / T9 + T10 |
| 8 | T12 | T6 + T11 |
| 9 | T13 | T12 |
| 10 | T14 ∥ T15 | T13 |
| 11 | T16 | T14 + T15 |
| 12 | T17 | T16 |

The waves follow three streams that join at T12:
- xlsx stream: T5 → T6 → T7
- KB/LLM stream: T8 → T9 → T11
- policy: T10

T7 is off the critical path, because nothing depends on it.
