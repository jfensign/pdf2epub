"""Tests for the conversion pipeline (Task 13, spec §7.3, §7.4, §7.7)."""

import json
import shutil
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from pdf2epub import pipeline
from pdf2epub.extract import Intermediate, WorkerTimeout
from pdf2epub.llm_repair import RepairReport
from pdf2epub.models import DocProfile, Lang, Route
from pdf2epub.ocr_prepass import PrepassResult
from pdf2epub.pipeline import convert_file, escalation, publish_name
from pdf2epub.sidecars import MarkdownUnavailable
from pdf2epub.validate import GateResult, GateUnavailable

requires_pandoc = pytest.mark.skipif(
    shutil.which("pandoc") is None, reason="pandoc not installed on PATH"
)


@pytest.fixture
def profile_stub():
    """A :class:`DocProfile` *instance* (``conftest.profile_stub`` is a factory)."""
    return DocProfile(
        pages=4,
        density_median=1500.0,
        raster_cov=0.0,
        column_score=0.0,
        lang=Lang.EN,
        route=Route.TEXT,
        metrics={"density_median": 1500.0, "raster_cov": 0.0},
    )


def stub_intermediate(workdir: Path) -> Intermediate:
    """Write a fake extraction (html with 'committee' + page/char meta) into ``workdir``.

    A plain helper rather than a fixture: the plan's test calls it from inside a
    nested monkeypatched function, where a fixture cannot be invoked.
    """
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    html = workdir / "document.html"
    html.write_text(
        "<html><body><h1>Chapter 1</h1><p>The committee met on Tuesday.</p>"
        "</body></html>",
        encoding="utf-8",
    )
    images = workdir / "images"
    images.mkdir(exist_ok=True)
    return Intermediate(html_path=html, images_dir=images, meta={"pages": 4, "chars": 2000})


def stub_happy_path(monkeypatch):
    """Stub the EPUBCheck gate as passing; packaging stays real (pandoc)."""
    monkeypatch.setattr(pipeline, "epubcheck", lambda epub, jar: GateResult(True, 0, 0, ""))


def test_escalation_mapping(profile_stub):
    p = replace(profile_stub, route=Route.TEXT)
    assert escalation(p, 1).route is Route.TEXT
    assert escalation(p, 2).route is Route.LAYOUT
    p2 = replace(profile_stub, route=Route.LAYOUT)
    assert escalation(p2, 2).force_ocr is True
    p3 = replace(profile_stub, route=Route.SCAN)
    assert escalation(p3, 2).oversample == 3.0


def test_corrupt_file_quarantined(tmp_cfg):
    src = tmp_cfg.inbox / "x.pdf"
    src.write_bytes(b"junk")
    res = convert_file(src, tmp_cfg)
    assert not res.ok and res.epub is None
    assert (tmp_cfg.quarantine / "x.pdf").exists()
    assert any("NotPdf" in p.read_text() for p in res.reports)


def test_encrypted_quarantined(tmp_cfg, make_encrypted_pdf):
    src = tmp_cfg.inbox / "e.pdf"
    make_encrypted_pdf(src)
    res = convert_file(src, tmp_cfg)
    assert not res.ok and (tmp_cfg.quarantine / "e.pdf").exists()


def test_worker_timeout_escalates(tmp_cfg, make_text_pdf, monkeypatch):
    src = tmp_cfg.inbox / "t.pdf"
    make_text_pdf(src, pages=4)
    calls = []

    def flaky(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        calls.append(route)
        if route is Route.TEXT:
            raise WorkerTimeout("hang")
        return stub_intermediate(workdir)

    monkeypatch.setattr(pipeline, "run_worker", flaky)
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert calls == [Route.TEXT, Route.LAYOUT] and res.ok


def test_publish_name_unique(tmp_path):
    a = tmp_path / "book.pdf"
    a.write_bytes(b"one")
    b = tmp_path / "sub" / "book.pdf"
    b.parent.mkdir()
    b.write_bytes(b"two")
    na, nb = publish_name(a), publish_name(b)
    assert na != nb and na.startswith("book-") and nb.startswith("book-")
    assert na.rsplit("-", 1)[1] == publish_name(a).rsplit("-", 1)[1]


def test_publish_unicode_name(tmp_path):
    p = tmp_path / "报告.pdf"
    p.write_bytes(b"x")
    assert publish_name(p).startswith("报告-")


# --- branches the plan's tests leave unexercised ---------------------------


def test_gate_failure_quarantines_and_never_publishes(tmp_cfg, make_text_pdf, monkeypatch):
    """A book EPUBCheck rejects is an attempt failure, not a publication (spec §7.5)."""
    src = tmp_cfg.inbox / "broken.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    monkeypatch.setattr(
        pipeline, "epubcheck", lambda epub, jar: GateResult(False, 3, 1, "RSC-002")
    )
    res = convert_file(src, tmp_cfg)
    assert not res.ok and res.epub is None
    assert (tmp_cfg.quarantine / "broken.pdf").exists()
    assert not list(tmp_cfg.library.glob("*.epub"))
    assert any("epubcheck" in p.read_text() for p in res.reports)


def test_low_yield_escalates_then_quarantines(tmp_cfg, make_text_pdf, monkeypatch):
    """A near-empty extraction is retried, then quarantined with ``ocr_low_yield``."""
    src = tmp_cfg.inbox / "thin.pdf"
    make_text_pdf(src, pages=4)
    routes = []

    def stub(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        routes.append(route)
        inter = stub_intermediate(workdir)
        inter.meta = {"pages": 4, "chars": 40}  # 10 chars/page < LOW_YIELD_CHARS_PER_PAGE
        return inter

    monkeypatch.setattr(pipeline, "run_worker", stub)
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert routes == [Route.TEXT, Route.LAYOUT]
    assert not res.ok and (tmp_cfg.quarantine / "thin.pdf").exists()
    assert any("ocr_low_yield" in p.read_text() for p in res.reports)


def test_scan_prepass_reprofile_routes_the_worker(tmp_cfg, make_text_pdf, monkeypatch):
    """After the prepass the OCR'd file is re-classified and the worker follows it."""
    src = tmp_cfg.inbox / "scan.pdf"
    make_text_pdf(src, pages=2)
    scan = DocProfile(
        pages=2,
        density_median=1.0,
        raster_cov=0.9,
        column_score=0.0,
        lang=Lang.EN,
        route=Route.SCAN,
        metrics={},
    )
    monkeypatch.setattr(
        pipeline,
        "profile_pdf",
        lambda path, cfg: scan if Path(path) == src else replace(scan, route=Route.TEXT),
    )

    def fake_prepass(path, cfg, workdir, oversample=None):
        workdir.mkdir(parents=True, exist_ok=True)
        ocr = workdir / "ocr.pdf"
        ocr.write_bytes(src.read_bytes())
        return PrepassResult(pdf=ocr, pages=2)

    monkeypatch.setattr(pipeline, "prepass", fake_prepass)
    routes = []

    def spy(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        routes.append(route)
        assert Path(pdf) != src  # the worker reads the prepass output, never the scan
        return stub_intermediate(workdir)

    monkeypatch.setattr(pipeline, "run_worker", spy)
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert routes == [Route.TEXT] and res.ok


def test_convert_file_applies_cfg_page_window(tmp_cfg, make_text_pdf, monkeypatch):
    """Watch mode honours PDF2EPUB_START_PAGE/MAX_PAGES without any CLI flag."""
    src = tmp_cfg.inbox / "window.pdf"
    make_text_pdf(src, pages=2)
    seen = []

    def spy(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        seen.append(page_range)
        return stub_intermediate(workdir)

    monkeypatch.setattr(pipeline, "run_worker", spy)
    stub_happy_path(monkeypatch)
    cfg = replace(tmp_cfg, start_page_from=3, max_pages_per_book=4)
    res = convert_file(src, cfg)
    assert res.ok and seen and all(p == (3, 6) for p in seen)


def test_explicit_page_range_overrides_cfg(tmp_cfg, make_text_pdf, monkeypatch):
    src = tmp_cfg.inbox / "window.pdf"
    make_text_pdf(src, pages=2)
    seen = []

    def spy(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        seen.append(page_range)
        return stub_intermediate(workdir)

    monkeypatch.setattr(pipeline, "run_worker", spy)
    stub_happy_path(monkeypatch)
    cfg = replace(tmp_cfg, start_page_from=3, max_pages_per_book=4)
    res = convert_file(src, cfg, page_range=(10, None))
    assert res.ok and seen and all(p == (10, None) for p in seen)


def test_scan_meta_uses_original_source(tmp_cfg, make_text_pdf, monkeypatch):
    """Book metadata reads the inbox PDF, never the prepass ``ocr.pdf`` (spec §7.4)."""
    src = tmp_cfg.inbox / "my-book.pdf"
    make_text_pdf(src, pages=2)
    scan = DocProfile(
        pages=2,
        density_median=1.0,
        raster_cov=0.9,
        column_score=0.0,
        lang=Lang.EN,
        route=Route.SCAN,
        metrics={},
    )
    monkeypatch.setattr(
        pipeline,
        "profile_pdf",
        lambda path, cfg: scan if Path(path) == src else replace(scan, route=Route.TEXT),
    )

    def fake_prepass(path, cfg, workdir, oversample=None):
        workdir.mkdir(parents=True, exist_ok=True)
        ocr = workdir / "ocr.pdf"
        ocr.write_bytes(src.read_bytes())
        return PrepassResult(pdf=ocr, pages=2)

    monkeypatch.setattr(pipeline, "prepass", fake_prepass)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)

    seen = []
    real_book_meta = pipeline.book_meta

    def spy_book_meta(pdf, profile, cfg=None):
        seen.append(Path(pdf))
        return real_book_meta(pdf, profile)

    monkeypatch.setattr(pipeline, "book_meta", spy_book_meta)
    res = convert_file(src, tmp_cfg)
    assert res.ok
    assert seen and all(p == src for p in seen), f"metadata used {seen}, not {src}"
    assert all(p.name != "ocr.pdf" for p in seen)


# --- final-review round: gate status, warnings, scratch hygiene, atomic publish


def _report_json(res) -> dict:
    """Parse the JSON sidecar of a finished job."""
    js = [p for p in res.reports if p.suffix == ".json"]
    assert js, f"no JSON report among {res.reports}"
    return json.loads(js[0].read_text())


def _report_md(res) -> str:
    """Read the markdown sidecar of a finished job."""
    md = [p for p in res.reports if p.suffix == ".md"]
    assert md, f"no markdown report among {res.reports}"
    return md[0].read_text()


def test_gate_unavailable_publishes_but_says_so(tmp_cfg, make_text_pdf, monkeypatch):
    """I1: a missing gate never blocks publication, but it is named in the report.

    A book that shipped unvalidated has to be tellable from one that passed, or a
    broken EPUBCheck bundle reads as a clean library forever.
    """
    src = tmp_cfg.inbox / "nogate.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    reason = "EPUBCheck jar not found: /nope/epubcheck.jar"

    def no_gate(epub, jar):
        raise GateUnavailable(reason)

    monkeypatch.setattr(pipeline, "epubcheck", no_gate)
    res = convert_file(src, tmp_cfg)
    assert res.ok and res.epub is not None  # policy: publish anyway
    gate = _report_json(res)["gate"]
    assert gate["status"] == "unavailable" and gate["reason"] == reason
    assert gate["ok"] is None and gate["errors"] is None
    assert f"Gate: unavailable ({reason})" in _report_md(res)


def test_gate_disabled_by_flag_skips_with_reason(tmp_cfg, make_text_pdf, monkeypatch):
    """``PDF2EPUB_GATE_ENABLED=false`` reads as ``skipped``, never as a pass.

    Switching the gate off is a choice, so it must look different from both a
    pass and an accident (``unavailable``) in the report.
    """
    src = tmp_cfg.inbox / "off.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))

    def never(epub, jar):  # pragma: no cover - the flag must prevent this call
        raise AssertionError("epubcheck must not run when the gate is disabled")

    monkeypatch.setattr(pipeline, "epubcheck", never)
    res = convert_file(src, replace(tmp_cfg, gate_enabled=False))
    assert res.ok and res.epub is not None  # publishing policy is unchanged
    assert _report_json(res)["gate"]["status"] == "skipped"
    assert "Gate: skipped (disabled via PDF2EPUB_GATE_ENABLED)" in _report_md(res)


def test_gate_pass_and_failure_are_told_apart_in_the_json(tmp_cfg, make_text_pdf, monkeypatch):
    """``status`` is the machine-readable verdict a consumer should read."""
    src = tmp_cfg.inbox / "gate.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    monkeypatch.setattr(
        pipeline, "epubcheck", lambda epub, jar: GateResult(True, 0, 0, "all good")
    )
    res = convert_file(src, tmp_cfg)
    assert res.ok
    gate = _report_json(res)["gate"]
    assert gate["status"] == "ok" and gate["ok"] is True


def test_publish_leaves_no_temporary_file(tmp_cfg, make_text_pdf, monkeypatch):
    """The EPUB is renamed into place, so the library never holds a half file."""
    src = tmp_cfg.inbox / "atomic.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert res.ok and res.epub is not None
    assert not list(tmp_cfg.library.glob("*.epub.tmp"))
    # epub + report.md + report.json + metadata.json and nothing else, from this job alone
    assert sorted(p.name for p in tmp_cfg.library.iterdir()) == sorted(
        [
            res.epub.name,
            f"{res.epub.stem}.report.md",
            f"{res.epub.stem}.report.json",
            f"{res.epub.stem}.metadata.json",
        ]
    )
    assert res.epub.stat().st_size > 0


@requires_pandoc
def test_publish_writes_metadata_and_markdown_sidecars(
    tmp_cfg, make_text_pdf, monkeypatch
):
    """``emit_markdown`` adds a readable .md beside the always-present metadata.json."""
    src = tmp_cfg.inbox / "sidecars.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)
    cfg = replace(tmp_cfg, emit_markdown=True)

    res = convert_file(src, cfg)

    assert res.ok and res.epub is not None
    meta_path = cfg.library / f"{res.epub.stem}.metadata.json"
    md_path = cfg.library / f"{res.epub.stem}.md"
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    assert payload["profile"] == "text"
    assert payload["gate_status"] == "ok"
    assert payload["sha256"] and payload["llm_repair"] is None
    assert md_path.read_text(encoding="utf-8").strip()
    # Both sidecars are reported back, so the queue can log what actually shipped.
    assert meta_path in res.reports and md_path in res.reports


def test_markdown_sidecar_cannot_fail_a_conversion(tmp_cfg, make_text_pdf, monkeypatch):
    """A markdown view is a bonus: losing it must not cost the reader the book."""
    src = tmp_cfg.inbox / "nopandoc.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)

    def unavailable(*_args, **_kwargs):
        raise MarkdownUnavailable("pandoc is not installed")

    monkeypatch.setattr(pipeline, "html_to_markdown", unavailable)
    cfg = replace(tmp_cfg, emit_markdown=True)

    res = convert_file(src, cfg)

    assert res.ok and res.epub is not None
    assert (cfg.library / f"{res.epub.stem}.metadata.json").exists()
    # The job's own ``<stem>.report.md`` still ships; only the markdown sidecar is gone.
    assert not (cfg.library / f"{res.epub.stem}.md").exists()


def test_stale_scratch_is_cleared_before_the_build(
    tmp_cfg, make_text_pdf, monkeypatch, png_factory
):
    """N6: re-dropping a different PDF under the same name used to inherit images.

    ``workdir_for`` keys on the inbox *path*, and both the extraction worker and
    ``package._stage_images`` keep files that already exist, so the previous
    book's ``build1/images`` could ship as this book's cover.
    """
    src = tmp_cfg.inbox / "book.pdf"
    make_text_pdf(src, pages=2)
    workdir = pipeline.workdir_for(src, tmp_cfg)
    stale_image = workdir / "build1" / "images" / "stale-cover.png"
    png_factory(stale_image, 60, 60)
    stale_html = workdir / "extract1" / "stale.html"
    stale_html.parent.mkdir(parents=True, exist_ok=True)
    stale_html.write_text("<html>previous book</html>", encoding="utf-8")
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert res.ok and res.epub is not None
    assert not stale_image.exists() and not stale_html.exists()
    with zipfile.ZipFile(res.epub) as archive:
        assert not [n for n in archive.namelist() if "stale-cover" in n]


def test_worker_warnings_reach_the_report(tmp_cfg, make_text_pdf, monkeypatch):
    """I4: an extraction that complains is recorded in the report, not only logged."""
    src = tmp_cfg.inbox / "whiny.pdf"
    make_text_pdf(src, pages=2)

    def chatty(pdf, route, force_ocr, cfg, workdir, *, page_range=None):
        inter = stub_intermediate(workdir)
        inter.meta = {
            "pages": 2,
            "chars": 2000,
            "warnings": ["docling PARTIAL_SUCCESS", "model download retried"],
        }
        return inter

    monkeypatch.setattr(pipeline, "run_worker", chatty)
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert res.ok
    assert _report_json(res)["attempts"][0]["warnings"] == [
        "docling PARTIAL_SUCCESS",
        "model download retried",
    ]
    assert "Warnings: docling PARTIAL_SUCCESS" in _report_md(res)


def test_worker_warnings_normalizes_both_shapes():
    """The worker complains as a stderr string or a list; both flatten to lines."""
    assert pipeline._worker_warnings({}) == ()
    assert pipeline._worker_warnings({"warnings": "one\ntwo\n"}) == ("one", "two")
    assert pipeline._worker_warnings({"warnings": ["a", "  "]}) == ("a",)


def test_unexpected_exception_quarantines_instead_of_raising(
    tmp_cfg, make_text_pdf, monkeypatch
):
    """N7: "never raises for a bad input" has to cover bugs, not only known errors."""
    src = tmp_cfg.inbox / "weird.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))

    def explode(html, out_dir, cfg, *args, **kwargs):
        raise KeyError("chapters")  # a bug, not a ConversionError

    monkeypatch.setattr(pipeline, "split_chapters", explode)
    res = convert_file(src, tmp_cfg)  # must not raise
    assert not res.ok and res.epub is None
    assert (tmp_cfg.quarantine / "weird.pdf").exists()
    assert res.error is not None
    assert res.error.startswith("KeyError:")
    assert any("KeyError" in p.read_text() for p in res.reports)


def test_reject_keeps_both_copies_when_sizes_match(tmp_cfg):
    """N5: same size, different bytes used to overwrite the older quarantined copy."""
    first, second = b"not a pdf, book A", b"not a pdf, book B"
    assert len(first) == len(second) and first != second
    kept = tmp_cfg.quarantine / "dup.pdf"
    kept.write_bytes(first)
    src = tmp_cfg.inbox / "dup.pdf"
    src.write_bytes(second)
    res = convert_file(src, tmp_cfg)
    assert not res.ok
    assert kept.read_bytes() == first  # the earlier reject survives untouched
    assert res.quarantine is not None
    assert res.quarantine != kept and res.quarantine.read_bytes() == second
    assert res.quarantine.name.startswith("dup-")
    assert any(res.quarantine.stem in p.stem for p in res.reports)  # matching sidecar


def test_reject_of_identical_bytes_reuses_the_name(tmp_cfg):
    """Re-dropping the same bad file is a re-reject, not a second copy on disk."""
    same = b"not a pdf at all"
    (tmp_cfg.quarantine / "same.pdf").write_bytes(same)
    src = tmp_cfg.inbox / "same.pdf"
    src.write_bytes(same)
    res = convert_file(src, tmp_cfg)
    assert res.quarantine is not None and res.quarantine.name == "same.pdf"
    assert sorted(p.name for p in tmp_cfg.quarantine.glob("same*")) == [
        "same.pdf",
        "same.report.json",
        "same.report.md",
    ]


# --- LLM repair pass (Task 7, design section 1 and 1b) ---------------------


def _epub_chapter_text(epub: Path) -> str:
    """Every XHTML part of a published EPUB, concatenated."""
    with zipfile.ZipFile(epub) as archive:
        return "".join(
            archive.read(name).decode("utf-8", "replace")
            for name in archive.namelist()
            if name.endswith((".xhtml", ".html"))
        )


def test_llm_repair_edits_ship_in_the_book_and_the_report(tmp_cfg, make_text_pdf, monkeypatch):
    """Section 1: an endpoint turns the conservative cleaner on, and it is recorded."""
    src = tmp_cfg.inbox / "repair.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)
    seen: list[str] = []

    def fake_repair(html: str, cfg):
        seen.append(html)
        return html.replace("committee", "COMMITTEE"), RepairReport(
            model=cfg.llm_model, base_url=cfg.llm_base_url, applied=1, skipped=2
        )

    monkeypatch.setattr(pipeline.llm_repair, "repair_html", fake_repair)
    cfg = replace(
        tmp_cfg, llm_base_url="http://127.0.0.1:8080/v1", llm_api_key="sekrit-value"
    )

    res = convert_file(src, cfg)

    assert res.ok and res.epub is not None
    assert len(seen) == 1, "one pass over the postprocessed HTML"
    assert "COMMITTEE" in _epub_chapter_text(res.epub)
    sidecar = pipeline.workdir_for(src, cfg) / "build1" / "llm-repair.json"
    assert json.loads(sidecar.read_text(encoding="utf-8"))["applied"] == 1
    meta = json.loads(
        (cfg.library / f"{res.epub.stem}.metadata.json").read_text(encoding="utf-8")
    )
    assert meta["llm_repair"]["applied"] == 1 and meta["llm_repair"]["skipped"] == 2
    # A report travels with the book, so the API key must never be in it.
    assert "sekrit-value" not in json.dumps(meta)


def test_llm_layout_entries_merge_into_the_report(tmp_cfg, make_text_pdf, monkeypatch):
    """Section 1b: per-page layout entries join the same report under ``layout``."""
    src = tmp_cfg.inbox / "layout.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)
    rendered: list[str] = []

    def fake_layout(html, src_pdf, cfg):
        rendered.append(Path(src_pdf).name)
        return html, [{"page": 2, "applied": 1, "verified": True, "issues": []}]

    monkeypatch.setattr(
        pipeline.llm_repair,
        "repair_html",
        lambda html, cfg: (html, RepairReport(model="m", base_url="u")),
    )
    monkeypatch.setattr(pipeline.llm_repair, "repair_layout", fake_layout)
    cfg = replace(tmp_cfg, llm_base_url="http://127.0.0.1:8080/v1", llm_layout=True)

    res = convert_file(src, cfg)

    assert res.ok and res.epub is not None
    assert rendered == ["layout.pdf"], "pages render from the original PDF, not a prepass"
    sidecar = pipeline.workdir_for(src, cfg) / "build1" / "llm-repair.json"
    assert json.loads(sidecar.read_text(encoding="utf-8"))["layout"][0]["page"] == 2
    meta = json.loads(
        (cfg.library / f"{res.epub.stem}.metadata.json").read_text(encoding="utf-8")
    )
    assert meta["llm_repair"]["layout"][0]["applied"] == 1


def test_llm_pass_is_off_without_configuration(tmp_cfg, make_text_pdf, monkeypatch):
    """No endpoint, no request: the default conversion must stay byte-identical."""
    src = tmp_cfg.inbox / "plain.pdf"
    make_text_pdf(src, pages=2)
    monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))
    stub_happy_path(monkeypatch)

    def never(html, cfg):
        raise AssertionError("the LLM pass must not run unconfigured")

    monkeypatch.setattr(pipeline.llm_repair, "repair_html", never)
    monkeypatch.setattr(pipeline.llm_repair, "repair_layout", never)

    res = convert_file(src, tmp_cfg)

    assert res.ok and res.epub is not None
    assert not (pipeline.workdir_for(src, tmp_cfg) / "build1" / "llm-repair.json").exists()
    meta = json.loads(
        (tmp_cfg.library / f"{res.epub.stem}.metadata.json").read_text(encoding="utf-8")
    )
    assert meta["llm_repair"] is None
    assert "committee" in _epub_chapter_text(res.epub)
