# qfill

Auto-fills security questionnaires (`.xlsx`) from previously completed ones, using Claude.
The output workbook is byte-identical to the input except for the answer cells. Low-confidence answers go to human review.

Assignment: [`docs/assignment.md`](docs/assignment.md) · Design: [`plans/qfill-prototype.md`](plans/qfill-prototype.md) · API: [`docs/api-contract.md`](docs/api-contract.md)

## Run

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
ant auth login                     # or: export ANTHROPIC_API_KEY=sk-ant-...
uv run qfill serve                 # http://127.0.0.1:8000
```

In the UI:

1. **Knowledge base → Ingest.** Loads the completed questionnaires from `kb/`.
2. **Upload** an empty questionnaire from `templates/`.
3. **Review** the answers flagged "needs review": edit or approve them.
4. **Download** the filled file. This is enabled once nothing is pending.

Run the commands from the repo root. Data is stored in `runs/` (SQLite DB, layout cache, uploads).

## CLI

```bash
uv run qfill ingest kb                                        # build the KB
uv run qfill parse templates/empty-questionnaire-piedpiper.xlsx  # show the detected layout as JSON
uv run qfill fill templates/empty-questionnaire-piedpiper.xlsx -o out.xlsx
```

`fill` writes nothing and exits 1 while any answer needs review.

## Config (env vars)

| Variable | Default |
|---|---|
| `QFILL_MODEL` | `claude-sonnet-5-5` |
| `QFILL_CONFIDENCE_THRESHOLD` | `0.75` |
| `QFILL_LLM_CONCURRENCY` | `5` |
| `QFILL_DATA_DIR` | `runs` |
| `QFILL_KB_DIR` | `kb` |

## Tests

```bash
uv run pytest                                  # offline; the recalc test needs LibreOffice
QFILL_LIVE_TESTS=1 uv run pytest tests/test_analyse_live.py   # real Claude calls
```
