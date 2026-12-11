"""Command-line interface: one-shot ``convert`` and the watch-folder ``serve``.

Both subcommands load configuration exclusively from the environment
(:func:`pdf2epub.config.Config.from_env`), so the same container image and the
same host venv behave identically given the same ``PDF2EPUB_*`` variables.
``serve`` is the long-running entrypoint used by systemd/docker: it recovers
interrupted jobs and then watches ``cfg.inbox`` forever (Ctrl-C exits 130).
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import shutil
import sys
from pathlib import Path

from pdf2epub.config import Config
from pdf2epub.pipeline import convert_file
from pdf2epub.queue import Queue
from pdf2epub.service import Service


def _version() -> str:
    """Version from installed distribution metadata, falling back to pyproject's."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("pdf2epub")
    except PackageNotFoundError:  # running from the source tree, not installed
        return "0.1.0"


#: Poll interval for the watch loop; the watchdog observer wakes it earlier.
POLL_SECONDS = 2.0


def build_parser() -> argparse.ArgumentParser:
    """Parser for the two subcommands defined in the plan: ``convert`` and ``serve``."""
    parser = argparse.ArgumentParser(
        prog="pdf2epub", description="Local PDF to reflowable EPUB3 conversion service."
    )
    parser.add_argument("--version", action="version", version=f"pdf2epub {_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    convert = sub.add_parser("convert", help="convert one PDF and exit")
    convert.add_argument("src", help="path to a PDF, or a directory of PDFs (batch)")
    convert.add_argument(
        "-o",
        "--out",
        default=None,
        help="copy the published EPUB here instead of leaving it in the library",
    )
    convert.add_argument(
        "--start-page",
        type=int,
        default=None,
        help="first PDF page to convert (1-based, inclusive)",
    )
    convert.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="stop after this many pages (requires --start-page)",
    )
    convert.add_argument("--title", default=None, help="override the book title")
    convert.add_argument("--author", default=None, help="override the author")
    convert.add_argument(
        "--lang", default=None, help="override the EPUB language tag (e.g. en, zh)"
    )

    sub.add_parser("serve", help="watch the inbox and convert forever (docker/systemd)")
    return parser


def _convert(src: str, out: str | None, cfg: Config, args) -> int:
    cfg = dataclasses.replace(
        cfg,
        title_override=args.title,
        author_override=args.author,
        lang_override=args.lang,
    )
    page_range = None
    if args.start_page is not None or args.max_pages is not None:
        if args.start_page is None:
            print("error: --max-pages requires --start-page", file=sys.stderr)
            return 2
        end = args.start_page + args.max_pages - 1 if args.max_pages else None
        page_range = (args.start_page, end)
    p = Path(src)
    if p.is_dir():
        if out is not None:
            print("error: -o is not supported for directory batches", file=sys.stderr)
            return 2
        pdfs = sorted(p.glob("*.pdf"))
        if not pdfs:
            print(f"error: no PDFs found in {p}", file=sys.stderr)
            return 2
        ok = failed = 0
        for pdf in pdfs:
            r = convert_file(pdf, cfg, page_range=page_range)
            ok += r.ok
            failed += not r.ok
            print(f"{pdf.name}: {'ok' if r.ok else 'FAILED'}")
        print(f"{ok} ok, {failed} failed")
        return 1 if failed else 0
    result = convert_file(Path(src), cfg, page_range=page_range)
    if not result.ok:
        return 1
    assert result.epub is not None  # convert_file guarantees epub on ok
    if out is not None:
        shutil.copyfile(result.epub, out)
    print(result.epub)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run one CLI invocation; returns the process exit code."""
    args = build_parser().parse_args(argv)
    cfg = Config.from_env()
    if args.cmd == "convert":
        return _convert(args.src, args.out, cfg, args)
    # serve: the loop itself recovers interrupted jobs, so call run_forever
    # exactly once — calling startup() here too would double-recover.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg.db.parent.mkdir(parents=True, exist_ok=True)
    service = Service(cfg, Queue(cfg.db, cfg.max_attempts))
    try:
        service.run_forever(poll_seconds=POLL_SECONDS)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
