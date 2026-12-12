"""Extraction worker: turn one PDF into document.html plus images/ (spec §7.3).

Runs as a subprocess so a CUDA failure or a docling crash kills only this process
(spec §7.8). Every docling import lives inside a function body so importing this
module stays cheap and works on a host without docling installed.
"""

from __future__ import annotations

import argparse
import html as html_module
import inspect
import json
import logging
import re
import traceback
from pathlib import Path

from pdf2epub.extract import Intermediate
from pdf2epub.models import Route

HTML_NAME = "document.html"
IMAGES_NAME = "images"
IMAGES_URI_PREFIX = "images/"
META_NAME = "intermediate.json"

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def resolve_device(requested: str | None) -> str:
    """Resolve the accelerator device, falling back to CPU when torch is absent."""
    if requested and requested != "auto":
        return requested
    try:
        import torch
    except ImportError:
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(getattr(torch, "backends", None), "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


def pipeline_options(
    route: Route,
    force_ocr: bool,
    device: str,
):
    """Build docling's PdfPipelineOptions for one route."""
    from docling.datamodel.pipeline_options import PdfPipelineOptions  # pyright: ignore[reportMissingImports]
    opts = PdfPipelineOptions(
        do_ocr=bool(force_ocr) or route is Route.SCAN,
        do_table_structure=route is Route.LAYOUT,
    )
    # Docling's standard PDF pipeline always runs the layout model, and 2.x
    # PdfPipelineOptions exposes no do_layout field; set it only when present so
    # the LAYOUT intent survives an API change instead of raising TypeError.
    if hasattr(opts, "do_layout"):
        opts.do_layout = route is Route.LAYOUT  # pyright: ignore[reportAttributeAccessIssue]
    _preserve_pictures(opts)
    _apply_device(opts, device)
    return opts


def _preserve_pictures(opts) -> None:
    """Ask docling to keep picture bitmaps; its defaults silently drop them.

    Docling 2.x ships ``generate_picture_images=False``, so exported pictures
    carry no bitmap, the HTML export emits no ``<img>`` tag, and a book with
    hundreds of embedded images packages as a text-only EPUB. Setting the flag
    (guarded for older docling without the field) makes ``export_to_html`` in
    referenced mode write the pictures and emit the tags the packager needs.
    """
    if hasattr(opts, "generate_picture_images"):
        opts.generate_picture_images = True  # pyright: ignore[reportAttributeAccessIssue]


def _apply_device(opts, device: str) -> None:
    try:
        from docling.datamodel.accelerator_options import AcceleratorOptions  # pyright: ignore[reportMissingImports]
    except ImportError:  # older docling exposed it only on pipeline_options
        from docling.datamodel import pipeline_options as _pipeline_options

        AcceleratorOptions = _pipeline_options.AcceleratorOptions  # pyright: ignore[reportPrivateImportUsage]

    for field in ("accelerator_options", "accelerator"):
        if hasattr(opts, field):
            setattr(opts, field, AcceleratorOptions(device=device))
            return
    log.warning("docling options expose no accelerator field; keeping its default device")


def intermediate_meta(html_text: str, document) -> dict:
    """Return the §8.1 telemetry: pages, visible characters, tables, figures."""
    return {
        "pages": _count(document, "pages"),
        "chars": _visible_chars(html_text),
        "tables": _count(document, "tables"),
        "figures": _count(document, "pictures"),
    }


def _count(document, attribute: str) -> int:
    try:
        return len(getattr(document, attribute))
    except (AttributeError, TypeError):
        return 0


def _visible_chars(html_text: str) -> int:
    text = html_module.unescape(_TAG_RE.sub(" ", html_text))
    return len(_SPACE_RE.sub(" ", text).strip())


def write_images(document, images_dir: Path) -> int:
    """Write every picture out as a PNG; fallback for docling without image_dir.

    Used when ``export_to_html`` cannot persist pictures itself. That export mode
    emits no ``<img>`` tags, so the caller keeps the figure count in ``meta`` and
    the markup simply has no images to resolve.
    """
    images_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for index, entry in enumerate(document.iterate_items()):
        item = entry[0] if isinstance(entry, tuple) else entry
        get_image = getattr(item, "get_image", None)
        if get_image is None:
            continue
        try:
            image = get_image(document)
            if image is None:
                continue
            image.save(images_dir / f"image_{index:06d}.png", format="PNG")
        except Exception as exc:  # noqa: BLE001 - one broken figure must not lose the document
            log.warning("could not export picture %d: %s", index, exc)
            continue
        written += 1
    return written


def _convert(
    converter_cls,
    input_format,
    pdf_format_option,
    opts,
    pdf: Path,
    page_range: tuple[int, int | None] | None = None,
):
    """Run docling once. Kept tiny so the OOM retry above reads clearly.

    The page window goes to ``convert()`` as docling's 1-based inclusive
    ``(start, end)``; an open end uses docling's own after-start bound. Older
    docling releases without the argument convert the whole document.
    """
    converter = converter_cls(
        # docling 2.157 names this argument ``format_options`` (it was
        # ``format_to_options`` in the version this module was first written
        # against, which is what the integration test used to fail on).
        format_options={input_format.PDF: pdf_format_option(pipeline_options=opts)}
    )
    kwargs: dict = {}
    if page_range is not None and "page_range" in inspect.signature(converter.convert).parameters:
        import sys

        start, end = page_range
        kwargs["page_range"] = (start, end if end is not None else sys.maxsize)
    return converter.convert(str(pdf), **kwargs)


# XML 1.0 forbids every C0 control codepoint except \t \n \r, plus \x7f:
# pandoc copies them into its XHTML output verbatim, and epubcheck then
# fails the whole build with FATAL(RSC-016) (Bull book: 2,013 \x00-\x1f
# chars from docling's text layer, FATAL at ch001.xhtml(37,4)).
_CONTROL_CHARS_RE = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f]")


def scrub_control_chars(html_text: str) -> str:
    """Remove codepoints an XML parser must reject; keep whitespace controls."""
    return _CONTROL_CHARS_RE.sub("", html_text)


def export_document(document, images_dir: Path) -> str:
    """Serialize the document to HTML with pictures written into ``images_dir``."""
    from docling_core.types.doc.base import (  # pyright: ignore[reportMissingImports]
        ImageRefMode,
    )
    export = document.export_to_html
    params = inspect.signature(export).parameters
    if "image_dir" in params:
        kwargs = {"image_mode": ImageRefMode.REFERENCED, "image_dir": str(images_dir)}
        if "image_uri_prefix" in params:
            kwargs["image_uri_prefix"] = IMAGES_URI_PREFIX
        return export(**kwargs)
    write_images(document, images_dir)
    return export()


def run_extraction(
    pdf: Path,
    route: Route,
    force_ocr: bool,
    device: str,
    out_dir: Path,
    page_range: tuple[int, int | None] | None = None,
) -> Intermediate:
    """Convert one PDF with docling into ``document.html`` plus ``images/``."""
    from docling.datamodel.base_models import InputFormat  # pyright: ignore[reportMissingImports]

    # PdfFormatOption lives in docling.document_converter as of docling 2.157;
    # docling.datamodel.pipeline_options no longer re-exports it.
    from docling.document_converter import (  # pyright: ignore[reportMissingImports]
        DocumentConverter,
        PdfFormatOption,
    )

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    images_dir = out_dir / IMAGES_NAME
    images_dir.mkdir(parents=True, exist_ok=True)

    opts = pipeline_options(route, force_ocr, device)
    try:
        result = _convert(DocumentConverter, InputFormat, PdfFormatOption, opts, pdf, page_range)
    except Exception as exc:  # narrowed below by the OOM signature
        if device != "cuda" or "out of memory" not in str(exc).lower():
            raise
        log.warning("CUDA out of memory for %s; retrying on CPU", pdf)
        opts = pipeline_options(route, force_ocr, "cpu")
        result = _convert(DocumentConverter, InputFormat, PdfFormatOption, opts, pdf, page_range)
    document = _checked_document(result, pdf)

    html_text = scrub_control_chars(export_document(document, images_dir))
    html_path = out_dir / HTML_NAME
    html_path.write_text(html_text, encoding="utf-8")
    if "data-page" not in html_text:
        # pdf2epub.headings.stage() needs per-block page attribution to keep a
        # section heading on its own spine page, and docling's HTML export does
        # not emit it. Loud rather than silently wrong (Task 5 carry-note).
        log.warning("exported HTML has no data-page attributes: heading staging will no-op")
    return Intermediate(
        html_path=html_path,
        images_dir=images_dir,
        meta=intermediate_meta(html_text, document),
    )


def _checked_document(result, pdf: Path):
    status = getattr(result, "status", None)
    name = getattr(status, "name", str(status))
    document = getattr(result, "document", None)
    errors = getattr(result, "errors", "")
    if document is None or name == "FAILURE":
        raise RuntimeError(f"docling failed to convert {pdf}: {errors}")
    if name == "PARTIAL_SUCCESS":
        log.warning("docling partial success for %s: %s", pdf, errors)
    return document


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdf2epub-worker", description="docling extraction worker (one PDF)"
    )
    parser.add_argument("--pdf", required=True, help="PDF file to extract")
    parser.add_argument("--route", required=True, choices=[r.value for r in Route])
    parser.add_argument("--force-ocr", action="store_true", help="run OCR even on text pages")
    parser.add_argument("--device", default="auto", help="auto, cpu, cuda or mps")
    parser.add_argument(
        "--start-page",
        type=int,
        default=None,
        help="first PDF page to process (1-based, inclusive)",
    )
    parser.add_argument(
        "--end-page",
        type=int,
        default=None,
        help="last PDF page to process (1-based, inclusive; default: last page)",
    )
    parser.add_argument("--out", required=True, help="directory for the extraction artifacts")
    return parser


def _page_range(args) -> tuple[int, int | None] | None:
    """CLI page flags as docling's window, or None for the whole document."""
    if args.start_page is None and args.end_page is None:
        return None
    start = args.start_page if args.start_page is not None else 1
    return (start, args.end_page)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    out = Path(args.out)
    try:
        out.mkdir(parents=True, exist_ok=True)
        inter = run_extraction(
            Path(args.pdf),
            Route(args.route),
            args.force_ocr,
            resolve_device(args.device),
            out,
            _page_range(args),
        )
        payload = {
            "html": str(inter.html_path.relative_to(out)),
            "images": str(inter.images_dir.relative_to(out)),
            **inter.meta,
        }
        (out / META_NAME).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001 - the parent reads the traceback tail, then quarantines
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
