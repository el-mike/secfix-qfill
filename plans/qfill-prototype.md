# qfill prototype: KB ingest, deterministic xlsx fill, HITL review UI

**Goal:** Fill an empty security questionnaire (.xlsx) from the KB, using Claude for answers. The output workbook stays byte-identical to the input except for the answer cells. A small FastAPI UI lists questionnaires and sends questions below the confidence threshold to a human for review.

## Current state
- Project skeleton exists: `src/qfill/cli.py` (argparse, no subcommands yet), `tests/test_smoke.py` and `tests/conftest.py` (pins sha256 of the source workbooks). Deps are `anthropic`, `lxml` and `pydantic`; `openpyxl` is dev-only for now.
- `kb/completed-questionnaire-piedpiper-v4.xlsx` has 12 Q/A rows. Header is on row 12 of `SaaS Questionnaire`. Context is in C (Category) and D (Item), both merged. The question is in E (Specifics) and the answer text in I. G (rating) is 0 on every row.
- There are two input layouts in `templates/`:
  - `empty-questionnaire-piedpiper.xlsx`: same layout as the KB file. G is the "Vendor Supplied Rating", on a 1–5 scale whose meanings are in the `Formulae` sheet's `Rating Key` (K3:L7). It was exported from Google Sheets, so it has drawings, an odd `xl/metadata` part and a `sheetsCustomData` checksum.
  - `sample-questionnaire-empty_v4.xlsx`: one sheet per section. Header is row 4: `Question | Response | Comment | attachment(s) | Follow-up…`. B uses a dropdown whose list comes from `X5:AA5` (`In place / Partially in place / Not in place / Not applicable`). C has a 4000-char limit (custom DV `LTE(LEN(C5),(4000))`). E (`Follow-up Question`, hidden) and F (`Follow-up Response`) hold follow-ups. Helper columns O–AA hold formulas (only E, O, P, Q are hidden). The Summary sheet counts answers through `<sheet>!W1`, which counts rows with B filled. On `data security & cryptography`, the template is already broken: `W9` and 15 other cells are `#REF!`, so `W1`, Summary `C9` and `C10` are `#REF!` whatever we fill, and that sheet's `B3` "Answered" counter is a literal string.
- Target cells already exist as styled empty `<c r=".." s=".."/>` elements, so we can fill them in place and keep their `s` style.
- Re-serializing a sheet or `workbook.xml` with lxml changes bytes even with no edits (line endings after the XML declaration), so the writer can't round-trip through lxml.

## Requirements
- Must: an analyse step that decides which columns and cells to fill without template-specific strings in code. Claude produces a layout mapping from a deterministic workbook profile; code validates the mapping and applies it deterministically. It must fail loudly on a mapping that doesn't fit the workbook.
- Must: in the output, every zip part is byte-identical to the input except the patched answer cells and `calcPr` (D4). The same answers must always produce the same bytes.
- Must: ingest the `kb/` xlsx files into a searchable store.
- Must: each question gets one confidence score (0–1). If it is below `QFILL_CONFIDENCE_THRESHOLD`, the question goes to human review. The confidence is stored, shown in the UI and returned by the API.
- Must: a FastAPI service with a JSON API (`docs/api-contract.md`) and two Jinja pages to list, upload, review (approve or edit) and download questionnaires.
- Must: cap uploads at 10 MB (`QFILL_MAX_UPLOAD_MB`). Larger files are rejected with `413 file_too_large`.
- Out of scope: auth, multi-tenancy, PDF/DOC loaders, attachments column, follow-up questions, async workers, feeding reviewed answers back into the KB.

## Approach
- **Reader (openpyxl, read-only, never saves):** reads cell values, merged ranges, data validations (DV) and hidden columns.
- **Analyse step (D14): Claude decides what to fill; code applies it deterministically.** No template-specific strings or header keywords in code.
  1. **Profile (`xlsx/profile.py`, deterministic):** a text profile of each sheet: used range, per-column value/formula counts, hidden flags, merged ranges, DVs with resolved options and max length, and the first 60 non-empty rows (cell values truncated to 120 chars, formulas marked).
  2. **Layout mapping (`analyse.py`, Claude):** one structured-output call (`messages.parse` → `LayoutMapping`). For each sheet it returns:
     - `is_questionnaire`
     - `header_row`, `question_column` and `context_columns`
     - `answer_columns` with a kind (`text`/`choice`/`rating`). A rating also gets `scale_min`/`scale_max` and an optional `scale_key_range` pointing at a legend in the workbook.
     - `ignored_columns`, each with a reason (`follow_up`, `attachment`, `requester_owned`, `computed`, `other`)

     The mapping is cached by workbook sha256 + model + prompt version, so the same file always gets the same mapping. There is no human confirmation of the layout (D15).
  3. **Spec (`xlsx/spec.py`, deterministic):** applies and validates the mapping, then builds the `QuestionnaireSpec`.
     - Validation: the sheet must exist; the header row and column letters must be in range; columns can't repeat; there must be at least one usable answer column and one question row; rating key values must be integers. Any violation raises `LayoutError` listing every problem. If no sheet is a questionnaire, that also raises `LayoutError` (API: `unsupported_layout`).
     - Code-enforced rules: hidden answer columns are skipped (`hidden`). Choice options and `max_len` come from the cell's own DV; a `choice` cell without a list becomes `text`. Rating labels are read from `scale_key_range`. Merged context values are spread to every row they cover.
     - A cell becomes a `Target` only if the question cell is non-empty and the target cell is empty (no value, no formula). Pre-filled answer cells are kept as they are (D10):
       - If every answer cell of a question is filled, the question is stored as `prefilled` and is never sent to the LLM. It doesn't count toward the review gate.
       - If only some are filled, the filled values go to the LLM as context, and only the empty cells are targets.
       - Each skipped column or cell is recorded with a reason (the LLM's reasons plus `hidden`, `has_value`, `formula`), and `qfill parse` shows them.
- **Writer (byte splice):** copies every zip entry with its original `ZipInfo` (order, date, compression). In the patched sheet XML, it replaces the exact bytes of each target's `<c r="X" s="N"/>` element. In `workbook.xml`, it replaces only the `<calcPr…/>` tag. Every other byte stays as it was. The splice fails loudly if the element isn't found exactly once, or isn't an empty self-closing cell. Text is written as `t="inlineStr"` with `<t xml:space="preserve">`, so `sharedStrings.xml` stays untouched; it is XML-escaped and stripped of characters that are illegal in XML 1.0. Ratings are written as numeric `<v>`. The `s` attribute is kept. It sets `fullCalcOnLoad="1"` on `calcPr`. lxml is used only to build and check each new cell fragment, never to re-serialize a whole part.
- **Verifier:** compares input and output part by part. Untouched parts must be byte-equal. For patched parts, it reverses the splices (puts the original cell and `calcPr` bytes back) and then requires byte equality with the input. It fails on any other difference. It runs in tests and before every download.
- **KB:** ingest uses the same analyse step in "read answers" mode (the cached mapping is reused). It produces `(question + context, answer, source cell)` entries and stores them in SQLite FTS5 (BM25).
- **Retrieval query (tokenized):** the question and its context are lowercased and split into word tokens (`\w+`). Stop words and 1-char tokens are dropped, and duplicates are removed. Each remaining token is double-quoted and the tokens are joined with `OR`, then ranked by `bm25()`. No raw question text ever reaches `MATCH`, so the questions' `/ ( ' > ? -` can't cause FTS5 syntax errors, and long questions still get hits.
- **Answer:** retrieve the top 5 KB entries and make one Claude call per question with a forced tool call, validated by pydantic:
  - `{choice?, rating?, text?, confidence, cited_ids[], rationale}`
  - `choice` is an enum of the DV options and `rating` is an int from 1 to 5. The prompt gives the meaning of each rating level, so the model rates its own answer against the question.
  - **No evidence (D9):** the prompt tells the model to leave all values empty when the KB hits don't support an answer, rather than guess (e.g. "Not in place"). Code then sets confidence to 0 and the reason to `no_evidence`. A reviewer must edit such an answer; it can't just be approved.
  - **Calls (D11):**
    - At most `QFILL_LLM_CONCURRENCY` (default 5) calls run at once, through an asyncio semaphore.
    - The SDK retries failed calls (`max_retries=3`).
    - The system prompt and tool schema are prompt-cached.
    - The raw model response is stored on the answer for auditing.
- **Confidence → review (deterministic):** the question is `needs_review` if any of these hold:
  - `confidence < threshold` (default 0.75)
  - no citations
  - a choice not in the options, a rating outside 1–5, or text longer than `max_len`
  - no evidence: all values empty (D9)

  Otherwise it is `auto_approved`. The threshold is saved on each questionnaire when it is created, so its status doesn't change if the env var changes later.
- **Restart recovery (D12):** on startup, any questionnaire still `filling` is set to `failed` with the error `interrupted`. It can be re-run with `POST …/fill`.
- **Flow:** upload (10 MB cap) → parse → fill in the background → review page (sortable by confidence; filter "needs review") → approve or edit → download, which runs write + verify. Download is blocked while anything is pending (D5).

## Changes (in build order: one step at a time)
| Area / file | Change |
|---|---|
| `src/qfill/xlsx/reader.py` | openpyxl load: values, merges, DV lists, hidden cols, sheet name → part path |
| `src/qfill/xlsx/profile.py`, `src/qfill/analyse.py`, `src/qfill/xlsx/spec.py`, `models.py` | Workbook profile; Claude `LayoutMapping` (cached); validated `build_spec` → `QuestionnaireSpec`, `Question`, `Target(cell, kind, options, labels, max_len)`, `Skipped(sheet, ref, reason, note)` |
| `src/qfill/xlsx/writer.py`, `verify.py` | byte-splice cell patch (inline string / number), `calcPr` splice, deterministic zip rebuild, reverse-splice part diff |
| `src/qfill/store.py` | SQLite at `runs/qfill.db`: `kb_documents`, `kb_entries` (+FTS5), `questionnaires(threshold)`, `questions`, `answers(confidence, status, review_reasons, raw_response)` |
| `src/qfill/kb/ingest.py` | `ingest(dir)`: xlsx → KB entries, idempotent by file hash |
| `src/qfill/answer.py` | Retrieval (tokenized FTS5 `OR` query), Claude call (semaphore, retries, prompt caching), no-evidence + confidence policy; the client is injectable so tests can mock it |
| `src/qfill/web/app.py` + `web/templates/*.html` | API from `docs/api-contract.md` + pages `/` and `/questionnaires/{id}`; upload size cap; startup recovery hook |
| `src/qfill/cli.py` | Subcommands `ingest`, `parse <xlsx>` (prints the spec JSON), `fill <xlsx>`, `serve` |
| `tests/` | Spec tests driven by fixture mappings in `tests/fixtures/layouts/` (Pied Piper: 12 questions with G+I targets; sample: 10 questions with B+C targets; invalid mappings fail), analyser tests with a fake client, an opt-in live analyser test (`QFILL_LIVE_TESTS=1`), writer integrity + determinism, a splice test that fails on a missing or non-empty target cell, recalc test (D4), confidence policy table test (incl. `no_evidence`), prefilled question/cell test, startup recovery test, upload cap test (413), FTS query builder test (questions with `/ ( ' > ?` return hits), KB ingest, pipeline + API tests with a fake LLM |

## Needed
- Deps: `openpyxl` (move from dev to runtime), `fastapi`, `uvicorn`, `jinja2`, `python-multipart`; `httpx` (dev).
- Env: `ANTHROPIC_API_KEY`, `QFILL_MODEL` (default `claude-sonnet-5-5`), `QFILL_CONFIDENCE_THRESHOLD` (default 0.75), `QFILL_LLM_CONCURRENCY` (default 5), `QFILL_MAX_UPLOAD_MB` (default 10).
- The D4 recalc test needs LibreOffice (`soffice`) on PATH. The test is skipped if it is missing.

## Risks / gotchas
- The model's self-reported confidence is poorly calibrated. Mitigation: also require citations, and keep the threshold configurable.
- Ratings rest on weak evidence, because the KB has no ratings. They will mostly come in with low confidence and go to review, which is expected.
- The Google Sheets export has a `roundtripDataChecksum`, which may not match after we edit. Leave it alone; Excel ignores it.
- The KB comes from a different questionnaire than `sample-questionnaire`, so expect many `needs_review` answers. That's fine: it exercises the human review path.
- openpyxl is used for reading only. Saving through it would drop drawings and extension parts.
- Some template cells are already broken (`#REF!` on `data security & cryptography`). We don't repair them, and tests ignore them (D4).
- The byte splice relies on target cells being empty and self-closing. Both templates follow that, and anything else fails loudly instead of being rewritten.

## Decisions (resolved)
- **D1.** The LLM fills the Pied Piper rating column G (1–5) together with the comment in I. F, H and J are left untouched.
- **D2.** Retrieval uses SQLite FTS5/BM25, behind a `search()` interface.
- **D3.** xlsx sources only.
- **D4.** Set `fullCalcOnLoad="1"`. To test it, convert the filled sample with headless LibreOffice, then read the cached values with openpyxl `data_only=True`. Cells that are already errors in the input (`t="e"`, e.g. `#REF!`) are ignored: the assertions cover only Summary cells whose source cells aren't broken in the template. In practice that means `C8` (`'access control'!W1`) must equal the number of `access control` questions answered with a Response (B). `C9` and `C10` are excluded because they come from the broken `data security & cryptography!W1`. A second test checks that `calcPr` is the only change outside the target cells. Finding (T7): LibreOffice 7.3 ignores `fullCalcOnLoad` with its default settings (`OOXMLRecalcMode` = never), so the test runs LibreOffice with `OOXMLRecalcMode=0` (always). That proves the filled cells drive the formulas (`C8` = 3 of 5 → 60%), but not that the flag takes effect. That needs a manual check in Excel.
- **D5.** Download returns 409 while any answer is `needs_review` or unanswered.
- **D6.** The writer byte-splices target cells and `calcPr`; no part is re-serialized through lxml. The verifier reverses the splices and requires byte equality.
- **D7.** Follow-up and attachment columns are excluded for now; the layout analysis records them as ignored with a reason.
- **D8.** The FTS5 query is built from tokens: quoted `\w+` tokens joined with `OR`. Raw question text is never passed to `MATCH`.
- **D9.** When there's no evidence, the model returns empty values. The answer gets confidence 0 and the reason `no_evidence`, and a reviewer must edit it.
- **D10.** Pre-filled answer cells are never overwritten. A fully pre-filled question is `prefilled` and skipped; for a partly filled one, the filled values are LLM context.
- **D11.** LLM calls: concurrency 5, SDK retries, prompt caching, and the raw response stored.
- **D12.** On startup, questionnaires stuck in `filling` are set to `failed` (`interrupted`).
- **D14.** The analyse step is Claude reading a deterministic sheet profile, with code validating and applying the mapping. Header keyword matching was rejected because structure alone can't tell a requester-owned column (Pied Piper F) from a responder column (G).
- **D15.** The layout mapping is never confirmed by a human. A mapping that passes validation is used; one that fails it fails the upload.
- **D13.** Uploads are capped at 10 MB. Prompt-injection hardening is deferred. A target cell with no `<c>` element (Pied Piper `I20`) is inserted into its existing `<row>` in column order, with the row's style (if `customFormat`), else the column's, else none. The verifier allows that one insertion. A missing or empty `<row>` still fails loudly.

## Done when
- `qfill parse` on both templates prints the expected questions, target cells and skipped columns/cells with reasons (follow-ups skipped). An unknown layout raises a clear error.
- The verifier passes on both filled templates: only target cells and `calcPr` differ, and two runs give identical bytes. Both files open in Excel/LibreOffice with styles, merges, dropdowns and drawings intact.
- The D4 recalc test passes: Summary counts that aren't already broken in the template reflect the filled answers.
- `qfill ingest kb/` stores 12 KB entries. Re-running it adds no duplicates.
- Every question shows its confidence in the API and UI. A question below the threshold is `needs_review` and blocks download until it is approved or edited.
- A question with no KB evidence comes back empty with `no_evidence` and can't be approved without an edit. Pre-filled cells are byte-identical in the output.
- `uv run pytest` is green with no network access (LLM mocked).
