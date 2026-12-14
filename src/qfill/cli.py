"""Command-line entry point. Subcommands are added as components land."""

import argparse
import asyncio
import sys
from pathlib import Path

from qfill import __version__


def _parse(xlsx: Path, layout: Path | None) -> int:
    from qfill.analyse import (
        ClaudeLayoutAnalyser,
        LayoutAnalysisError,
        StaticLayoutAnalyser,
        analyse_workbook,
    )
    from qfill.config import Settings
    from qfill.xlsx.reader import ReaderError, open_workbook
    from qfill.xlsx.spec import LayoutError

    try:
        book = open_workbook(xlsx)
    except (ReaderError, FileNotFoundError) as e:
        print(f"error: {xlsx}: {e}", file=sys.stderr)
        return 2
    if layout is not None:
        try:
            analyser = StaticLayoutAnalyser.from_file(layout)
        except (OSError, ValueError) as e:  # ValueError covers JSON and pydantic errors
            print(f"error: {layout}: invalid layout mapping: {e}", file=sys.stderr)
            return 2
    else:
        from anthropic import AsyncAnthropic

        settings = Settings.from_env()
        analyser = ClaudeLayoutAnalyser(
            AsyncAnthropic(), settings.model, cache_dir=settings.data_dir / "layouts"
        )
    try:
        spec = asyncio.run(analyse_workbook(book, analyser))
    except LayoutError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except LayoutAnalysisError as e:
        print(f"error: layout analysis failed: {e}", file=sys.stderr)
        return 1
    print(spec.model_dump_json(indent=2))
    return 0


def _fill(xlsx: Path, output: Path, layout: Path | None) -> int:
    """Upload + fill + export in one go. Writes nothing while answers still need review (D5)."""
    from qfill.analyse import (
        LayoutAnalysisError,
        StaticLayoutAnalyser,
        default_layout_analyser,
    )
    from qfill.answer import default_answerer
    from qfill.config import Settings
    from qfill.pipeline import ExportFailed, PendingReview, Pipeline
    from qfill.store import Store
    from qfill.xlsx.reader import ReaderError
    from qfill.xlsx.spec import LayoutError

    settings = Settings.from_env()
    try:
        content = xlsx.read_bytes()
        analyser = (
            StaticLayoutAnalyser.from_file(layout) if layout else default_layout_analyser(settings)
        )
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    with Store(settings.data_dir / "qfill.db") as store:
        if store.count_kb_entries() == 0:
            print("error: the KB is empty; run `qfill ingest` first", file=sys.stderr)
            return 1
        pipeline = Pipeline(store, settings, analyser, default_answerer(settings))

        async def run():
            created = await pipeline.create_questionnaire(xlsx.name, content)
            return await pipeline.run_fill(created.id)

        try:
            questionnaire = asyncio.run(run())
        except ReaderError as e:
            print(f"error: {xlsx}: {e}", file=sys.stderr)
            return 2
        except (LayoutError, LayoutAnalysisError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        c = questionnaire.counts
        print(
            f"questionnaire {questionnaire.id}: {c.total} questions, {c.approved} approved,"
            f" {c.needs_review} need review, {c.prefilled} prefilled",
            file=sys.stderr,
        )
        try:
            export = pipeline.export(questionnaire.id)
        except PendingReview as e:
            pending = {s.id: s for s in store.list_questions(questionnaire.id)}
            print("not written: these questions need review (use `qfill serve`):", file=sys.stderr)
            for qid in e.question_ids:
                s = pending[qid]
                reasons = ", ".join(s.answer.review_reasons) if s.answer else "unanswered"
                print(f"  - {s.question.id}: {s.question.text[:70]} [{reasons}]", file=sys.stderr)
            return 1
        except ExportFailed as e:
            print(f"error: {e}", file=sys.stderr)
            if e.report:
                for diff in e.report.unexpected_diffs:
                    print(f"  - {diff}", file=sys.stderr)
            return 1
    output.write_bytes(export.data)
    print(f"wrote {output} (verified: {', '.join(export.report.changed_parts)})", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qfill", description=__doc__)
    parser.add_argument("--version", action="version", version=f"qfill {__version__}")
    sub = parser.add_subparsers(dest="command")

    parse = sub.add_parser("parse", help="analyse a questionnaire and print its spec as JSON")
    parse.add_argument("xlsx", type=Path, help="questionnaire workbook (.xlsx)")
    parse.add_argument(
        "--layout",
        type=Path,
        help="use this saved layout mapping (JSON) instead of asking Claude",
    )

    serve = sub.add_parser("serve", help="run the web UI and JSON API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true", help="auto-reload on code changes")

    fill = sub.add_parser("fill", help="analyse, answer and write a questionnaire (needs an ingested KB)")
    fill.add_argument("xlsx", type=Path, help="questionnaire workbook (.xlsx)")
    fill.add_argument("-o", "--output", type=Path, required=True, help="where to write the filled .xlsx")
    fill.add_argument(
        "--layout",
        type=Path,
        help="use this saved layout mapping (JSON) instead of asking Claude",
    )

    ingest = sub.add_parser("ingest", help="ingest completed questionnaires (.xlsx) into the KB")
    ingest.add_argument("dir", nargs="?", default="kb", help="directory of .xlsx files (default: kb)")
    ingest.add_argument(
        "--layouts",
        metavar="DIR",
        help="use saved layout mappings <DIR>/<file stem>.json instead of calling Claude",
    )
    return parser


def _ingest(args: argparse.Namespace) -> int:
    import asyncio
    import json
    import sys
    from pathlib import Path

    from qfill.analyse import StaticLayoutAnalyser, default_layout_analyser
    from qfill.config import Settings
    from qfill.kb.ingest import KbLayoutError, ingest
    from qfill.store import Store

    settings = Settings.from_env()
    if args.layouts:

        class _DirAnalyser:
            async def analyse(self, book):
                return await StaticLayoutAnalyser.from_file(Path(args.layouts) / f"{book.path.stem}.json").analyse(book)

        analyser = _DirAnalyser()
    else:
        analyser = default_layout_analyser(settings)
    with Store(settings.data_dir / "qfill.db") as store:
        try:
            result = asyncio.run(ingest(store, args.dir, analyser))
        except KbLayoutError as e:
            print(f"error: unsupported layout in {e.filename}:", file=sys.stderr)
            for problem in e.problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
    print(json.dumps(result.model_dump(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "parse":
        return _parse(args.xlsx, args.layout)
    if args.command == "serve":
        import uvicorn

        uvicorn.run("qfill.web.app:default_app", factory=True, host=args.host, port=args.port, reload=args.reload)
        return 0
    if args.command == "ingest":
        return _ingest(args)
    if args.command == "fill":
        return _fill(args.xlsx, args.output, args.layout)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
