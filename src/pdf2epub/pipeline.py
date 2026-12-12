"""Conversion pipeline: profile → route → extract → postprocess → gate → publish (spec §7).

The stages below are module-level names on purpose: tests monkeypatch them
(:func:`run_worker`, :func:`prepass`, :func:`epubcheck`) without needing a real
PDF behind every decision. Everything a job touches lives under the ``Config``
directories, and every job ends with a report next to its outcome (spec §8).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from pdf2epub import llm_repair
from pdf2epub.classify import (
    LOW_YIELD_CHARS_PER_PAGE,
    EncryptedPdfError,
    NotPdfError,
    profile_pdf,
)
from pdf2epub.config import Config
from pdf2epub.cover import extract_page1_cover
from pdf2epub.extract import Intermediate, run_worker
from pdf2epub.images import apply_manifest, externalize_data_uris, optimize_images
from pdf2epub.mathml import convert_math
from pdf2epub.models import DocProfile, Route
from pdf2epub.ocr_prepass import prepass
from pdf2epub.package import BookMeta, book_meta, build_epub
from pdf2epub.postprocess import repair_document, split_chapters
from pdf2epub.report import Attempt, GateReport, ReportData, write_report
from pdf2epub.sidecars import MarkdownUnavailable, html_to_markdown, write_sidecars
from pdf2epub.validate import GateUnavailable, epubcheck

log = logging.getLogger("pdf2epub.pipeline")

__all__ = [
    "ConversionError",
    "ConvertResult",
    "ExtractPlan",
    "convert_file",
    "escalation",
    "publish_name",
]

SLUG_MAX_LEN = 80
DIGEST_LEN = 8
ESCALATED_OVERSAMPLE = 3.0
WORKDIR_DIGEST_LEN = 8


class ConversionError(Exception):
    """A job failed for a reason the pipeline recognises (e.g. low OCR yield)."""


@dataclass
class ExtractPlan:
    """How one attempt should extract: which route, with which OCR knobs."""

    route: Route
    force_ocr: bool = False
    oversample: float | None = None
    # 1-based inclusive page window from --start-page/--max-pages, or None.
    page_start: int | None = None
    page_end: int | None = None


@dataclass
class ConvertResult:
    """Outcome of one job — the CLI's exit code and the service's next state."""

    ok: bool
    epub: Path | None
    # Everything that shipped next to the EPUB: the two reports and the sidecars.
    reports: list[Path]
    quarantine: Path | None
    # Why a failure failed (e.g. the quarantine reason), so the service can
    # record the real reason in the queue instead of guessing from artefact names.
    error: str | None = None


def escalation(profile: DocProfile, attempt: int) -> ExtractPlan:
    """Route for ``attempt`` (1-based): attempt 1 trusts the classifier, later ones escalate.

    * ``TEXT`` → ``LAYOUT`` (Docling's reading-order model, still no OCR)
    * ``LAYOUT`` → same route with ``force_ocr=True``
    * ``SCAN`` → same route with a higher render oversample, so the *prepass*
      re-renders at 3x rather than the worker's 2x default
    """
    if attempt <= 1:
        return ExtractPlan(profile.route)
    if profile.route is Route.TEXT:
        return ExtractPlan(Route.LAYOUT)
    if profile.route is Route.LAYOUT:
        return ExtractPlan(Route.LAYOUT, force_ocr=True)
    return ExtractPlan(Route.SCAN, oversample=ESCALATED_OVERSAMPLE)


def publish_name(src: Path) -> str:
    """Unique library filename for ``src``: readable slug plus a content digest.

    The digest is of the file *bytes*, so two different books with the same title
    cannot overwrite each other, and re-processing the same file yields the same
    name (idempotent republish).
    """
    digest = sha256_of(src)[:DIGEST_LEN]
    slug = re.sub(r"[^\w.\-]+", "-", src.stem).strip("-")[:SLUG_MAX_LEN]
    return f"{slug or 'document'}-{digest}.epub"


def sha256_of(path: Path) -> str:
    """Hex SHA-256 of a file's bytes — identity for names and collision checks."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wipe_dir(path: Path) -> None:
    """Delete ``path`` if it exists, logging instead of raising when it cannot go.

    A stale scratch tree is the precondition for shipping another book's images,
    so every attempt wipes its directories first; a wipe that fails (permissions
    on a bind mount) is logged rather than aborting the job.
    """
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        log.warning("could not clear stale scratch dir %s: %s", path, exc)


def workdir_for(src: Path, cfg: Config) -> Path:
    """Scratch directory for ``src``; keyed by its absolute path."""
    key = hashlib.sha256(str(src.resolve()).encode()).hexdigest()[:WORKDIR_DIGEST_LEN]
    return cfg.work / key


@dataclass
class _Outcome:
    """What one successful attempt produced, before publishing."""

    epub: Path
    gate: GateReport
    chars_per_page: float
    profile: DocProfile
    warnings: tuple[str, ...] = ()
    meta: BookMeta | None = None
    markdown: Path | None = None
    # Filled by the LLM repair stage (Task 7); nothing sets it yet.
    llm_report: dict | None = None


def _worker_warnings(meta: dict) -> tuple[str, ...]:
    """The extraction worker's complaints, normalised to one string per line.

    :mod:`pdf2epub.extract` stores the worker's stderr tail as a string, while a
    worker may write its own ``warnings`` field as a list, so both shapes are
    flattened for the log line and the report.
    """
    raw = meta.get("warnings")
    if raw is None:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    return tuple(
        stripped for item in items for stripped in str(item).splitlines() if stripped.strip()
    )


def _chars_per_page(meta: dict, ocr_pages: int | None) -> float:
    """Chars per page from the worker's meta, or 0.0 when it cannot be computed.

    A zero yield trips :data:`LOW_YIELD_CHARS_PER_PAGE`, so a malformed meta
    degrades into an escalation rather than a crash.
    """
    pages = ocr_pages if ocr_pages is not None else meta.get("pages")
    chars = meta.get("chars")
    try:
        pages_f, chars_f = float(pages), float(chars)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return chars_f / pages_f if pages_f > 0 else 0.0


def _merged_source(chapters: list[Path], out_dir: Path) -> Path:
    """Concatenate the chapter files, in order, into ``out_dir/"chapters-all.html"".

    The chapters share a directory, so the merged document keeps resolving the
    same images and stylesheet, and pandoc sees the whole book in reading order.
    """
    merged = out_dir / "chapters-all.html"
    parts = [path.read_text(encoding="utf-8", errors="replace") for path in chapters]
    merged.write_text("\n".join(parts), encoding="utf-8")
    return merged


def _postprocess(
    inter: Intermediate,
    src_pdf: Path,
    profile: DocProfile,
    cfg: Config,
    out_dir: Path,
    meta_src_pdf: Path | None = None,
) -> tuple[Path, BookMeta, Path | None, dict | None]:
    """Postprocess an extraction into an EPUB (spec §7.3): embed → optimise → repair → split → package.

    Returns ``(epub, meta, markdown, llm_report)``. ``markdown`` is the GFM sidecar
    source and is ``None`` unless ``cfg.emit_markdown`` is set and pandoc produced
    it. ``llm_report`` is ``None`` unless the LLM pass was configured (Task 7).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    images_out = out_dir / "images"
    html = inter.html_path.read_text(encoding="utf-8", errors="replace")

    html, embedded = externalize_data_uris(html, images_out)
    manifest = optimize_images(inter.images_dir, images_out, cfg)
    html = apply_manifest(html, manifest)
    html, stats = repair_document(html, profile.lang, cfg)
    html, formulas = convert_math(html)
    # Page provenance and metadata come from the *original* file: a prepass output
    # is always named ocr.pdf, so a scan with no embedded /Title would be titled
    # "ocr", and its page numbers would index the wrong PDF.
    meta_src = meta_src_pdf if meta_src_pdf is not None else src_pdf
    html, llm_report = _llm_repair(html, meta_src, cfg, out_dir)
    chapters = split_chapters(html, out_dir / "chapters", cfg)
    log.info(
        "postprocess: %d inline images, %d optimised, %d joins, %d furniture blocks, "
        "%d headings mapped, %d images kept, %d formulas",
        embedded,
        len(manifest),
        stats.joins,
        stats.furniture_removed,
        stats.headings_mapped,
        stats.images,
        formulas,
    )
    epub = out_dir / "book.epub"
    meta = book_meta(meta_src, profile, cfg)
    # A scan's page 1 *is* the cover photograph; docling drops it as page
    # background, so read it back from the PDF or the packager would pick a
    # publisher logo by name order.
    cover = extract_page1_cover(meta_src, images_out)
    build_epub(chapters, images_out, meta, cfg.css, epub, cover_image=cover)
    markdown: Path | None = None
    if cfg.emit_markdown:
        # A sidecar is a convenience view of the book: a missing or failing
        # pandoc must never turn a good conversion into a failed job.
        try:
            markdown = out_dir / "book.md"
            html_to_markdown(
                chapters[0] if len(chapters) == 1 else _merged_source(chapters, out_dir),
                markdown,
            )
        except (MarkdownUnavailable, subprocess.SubprocessError, OSError) as exc:
            log.warning("markdown sidecar skipped: %s", exc)
            markdown = None
    return epub, meta, markdown, llm_report


LLM_REPORT_NAME = "llm-repair.json"


def _llm_repair(
    html: str, src_pdf: Path, cfg: Config, out_dir: Path
) -> tuple[str, dict | None]:
    """Run the configured LLM passes (Task 7) and return their combined report.

    Both passes are opt-in and both are advisory: they may rewrite text inside the
    tags the reader already has, but they never run model-written code, and the
    EPUBCheck gate downstream still decides whether the book ships. The report is
    ``None`` when neither pass ran, which is the default and keeps a plain
    conversion plain; the HTML is returned either way, edited or not.
    """
    report: dict | None = None
    if llm_repair.enabled(cfg):
        html_, text_report = llm_repair.repair_html(html, cfg)
        html = html_
        report = asdict(text_report)
    if llm_repair.layout_enabled(cfg):
        html_, layout_entries = llm_repair.repair_layout(html, src_pdf, cfg)
        html = html_
        report = {**(report or {}), "layout": layout_entries}
    if report is not None:
        # Kept in the workdir, not the library: it is a diagnostic of what the
        # model asked for, and the summary already rides in metadata.json.
        (out_dir / LLM_REPORT_NAME).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return html, report


def _gate(epub: Path, cfg: Config) -> GateReport:
    """EPUBCheck as a report-ready verdict (spec §7.5).

    An unavailable gate never blocks publication — that is policy — but it is
    recorded as ``status="unavailable"`` with the reason, so a book that shipped
    unvalidated is distinguishable from one that passed in every report.
    """
    if not cfg.gate_enabled:
        log.info("EPUBCheck gate disabled via PDF2EPUB_GATE_ENABLED")
        return GateReport(status="skipped", reason="disabled via PDF2EPUB_GATE_ENABLED")
    try:
        result = epubcheck(epub, cfg.epubcheck_jar)
    except GateUnavailable as exc:
        log.warning("EPUBCheck unavailable, publishing unvalidated: %s", exc)
        return GateReport(status="unavailable", reason=str(exc))
    return GateReport(
        status="ok" if result.ok else "failed",
        ok=result.ok,
        errors=result.errors,
        warnings=result.warnings,
        output=result.output,
    )


def _attempt(
    src: Path,
    cfg: Config,
    workdir: Path,
    profile: DocProfile,
    plan: ExtractPlan,
    number: int,
) -> _Outcome:
    """Run one extraction attempt end to end; raises on any failure (caller retries)."""
    source = src
    used_profile = profile
    ocr_pages: int | None = None

    # ``workdir_for`` keys on the inbox *path*, so re-dropping a different PDF
    # under the same name reuses this scratch tree — and both the extraction
    # worker and ``package._stage_images`` keep files that already exist. Wipe
    # the attempt's directories first, or the previous book's images and cover
    # can ride along into this one.
    wipe_dir(workdir / f"extract{number}")
    wipe_dir(workdir / f"build{number}")

    if plan.route is Route.SCAN:
        # Prepass first, then classify the OCR'd file and continue with *that*
        # route (spec §7.4) — the worker never sees an image-only page.
        pre = prepass(src, cfg, workdir / f"prepass{number}", oversample=plan.oversample)
        source, ocr_pages = pre.pdf, pre.pages
        reprofiled = profile_pdf(source, cfg)
        # A re-profile that still reads as a scan keeps the OCR route, so the
        # worker force-OCRs the prepass output instead of trusting its text layer.
        route = reprofiled.route if reprofiled.route is not Route.SCAN else plan.route
        used_profile = replace(reprofiled, route=route)
        plan = replace(plan, route=route)

    inter = run_worker(
        source,
        plan.route,
        plan.force_ocr,
        cfg,
        workdir / f"extract{number}",
        page_range=(plan.page_start, plan.page_end)
        if plan.page_start is not None
        else None,
    )
    warnings = _worker_warnings(inter.meta)
    if warnings:
        # Exit 0 is not the same as a clean run; keep the complaint visible.
        log.warning("%s: extraction worker reported trouble: %s", src.name, warnings)
    chars = _chars_per_page(inter.meta, ocr_pages)
    if chars < LOW_YIELD_CHARS_PER_PAGE:
        # Not terminal: the next attempt escalates the route (spec §7.7).
        raise ConversionError(
            f"ocr_low_yield: {chars:.1f} chars/page < {LOW_YIELD_CHARS_PER_PAGE}"
        )

    epub, meta, markdown, llm_report = _postprocess(
        inter, source, used_profile, cfg, workdir / f"build{number}", meta_src_pdf=src
    )
    return _Outcome(
        epub,
        _gate(epub, cfg),
        chars,
        used_profile,
        warnings,
        meta=meta,
        markdown=markdown,
        llm_report=llm_report,
    )


def _reject(src: Path, cfg: Config, data: ReportData) -> ConvertResult:
    """Quarantine ``src``, write its report, and return a failed result."""
    cfg.quarantine.mkdir(parents=True, exist_ok=True)
    target = cfg.quarantine / src.name
    if target.exists() and sha256_of(target) != sha256_of(src):
        # Same name, different bytes: keep both copies instead of overwriting the
        # earlier one (equal size would otherwise hide a different book).
        target = cfg.quarantine / f"{src.stem}-{sha256_of(src)[:DIGEST_LEN]}{src.suffix}"
    shutil.copyfile(src, target)
    data.quarantine = target
    log.warning("quarantined %s: %s", src, data.error)
    # The report is the quarantined file's sidecar, not a library entry (spec §8).
    reports = list(write_report(cfg.quarantine, target.stem, data))
    return ConvertResult(
        ok=False, epub=None, reports=reports, quarantine=target, error=data.error
    )


def _cfg_page_window(cfg: Config) -> tuple[int, int | None] | None:
    """The watch-mode page window implied by config, or None for whole books."""
    if cfg.start_page_from is None:
        return None
    end = (
        cfg.start_page_from + cfg.max_pages_per_book - 1
        if cfg.max_pages_per_book is not None
        else None
    )
    return (cfg.start_page_from, end)


def convert_file(
    src: Path, cfg: Config, page_range: tuple[int, int | None] | None = None
) -> ConvertResult:
    """Convert one PDF, escalating routes up to ``cfg.max_attempts``, then publish or quarantine.

    Never raises for a bad input: an unreadable or encrypted PDF is quarantined with
    a report, and a queue transition records the failure (spec §7.7).

    ``page_range`` is a 1-based ``(start, end)`` window with an open ``None`` end;
    it survives every escalation attempt. When omitted, the configured
    ``cfg.start_page_from`` / ``cfg.max_pages_per_book`` window applies, so
    watch mode honours the same limits as the CLI.
    """
    if page_range is None:
        page_range = _cfg_page_window(cfg)
    started = time.monotonic()
    workdir = workdir_for(src, cfg)
    workdir.mkdir(parents=True, exist_ok=True)
    attempts: list[Attempt] = []

    def elapsed() -> float:
        return time.monotonic() - started

    try:
        profile = profile_pdf(src, cfg)
    except (NotPdfError, EncryptedPdfError) as exc:
        name = type(exc).__name__
        return _reject(src, cfg, ReportData(None, error=f"{name}: {exc}", total_s=elapsed()))
    if cfg.force_route is not None:
        profile = replace(profile, route=cfg.force_route)

    log.info("%s: %d pages, route=%s", src.name, profile.pages, profile.route.value)
    last_error: str | None = None
    last_gate: GateReport | None = None

    for number in range(1, cfg.max_attempts + 1):
        plan = escalation(profile, number)
        if page_range is not None:
            plan = replace(plan, page_start=page_range[0], page_end=page_range[1])
        began = time.monotonic()
        try:
            outcome = _attempt(src, cfg, workdir, profile, plan, number)
        except Exception as exc:  # noqa: BLE001
            # Any failure is an attempt failure, including the unexpected ones:
            # "never raises for a bad input" only holds if nothing escapes here,
            # so a bug still lands as a quarantined file plus a report.
            last_error = f"{type(exc).__name__}: {exc}"
            attempts.append(
                Attempt(number, plan.route, plan.force_ocr, plan.oversample,
                        time.monotonic() - began, None, last_error)
            )
            log.warning("attempt %d (%s) failed: %s", number, plan.route.value, last_error)
            continue

        attempts.append(
            Attempt(number, outcome.profile.route, plan.force_ocr, plan.oversample,
                    time.monotonic() - began, outcome.chars_per_page, None,
                    outcome.warnings)
        )
        if outcome.gate.status == "failed":
            # A broken book is an attempt failure, never a publish (spec §7.5).
            last_gate = outcome.gate
            last_error = (
                f"epubcheck: {outcome.gate.errors} errors, {outcome.gate.warnings} warnings"
            )
            attempts[-1].error = last_error
            log.warning("attempt %d failed the gate: %s", number, last_error)
            continue

        cfg.library.mkdir(parents=True, exist_ok=True)
        published = cfg.library / publish_name(src)
        # Publish atomically: copy to a scratch name, then rename, so a reader or
        # a library sync never opens a half-written EPUB.
        staging = published.with_suffix(".epub.tmp")
        shutil.copyfile(outcome.epub, staging)
        os.replace(staging, published)
        data = ReportData(outcome.profile, attempts, outcome.gate, published,
                          None, None, elapsed())
        # Same stem as the EPUB, so a book and its report stay paired (spec §8).
        reports = list(write_report(cfg.library, published.stem, data))
        if outcome.meta is not None:
            # metadata.json always ships; the .md only when it was produced.
            try:
                reports += write_sidecars(
                    library=cfg.library,
                    stem=published.stem,
                    meta=outcome.meta,
                    profile=outcome.profile,
                    gate=outcome.gate,
                    epub=published,
                    markdown_src=outcome.markdown if cfg.emit_markdown else None,
                    llm=outcome.llm_report,
                )
            except OSError as exc:  # sidecars never fail a conversion
                log.warning("sidecars skipped: %s", exc)
        log.info("published %s -> %s", src.name, published)
        return ConvertResult(ok=True, epub=published, reports=reports, quarantine=None)

    return _reject(
        src, cfg, ReportData(profile, attempts, last_gate, None, None, last_error, elapsed())
    )
