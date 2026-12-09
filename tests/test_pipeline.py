"""Tests for the conversion pipeline (Task 13, spec §7.3, §7.4, §7.7)."""

from dataclasses import replace
from pathlib import Path

import pytest

from pdf2epub import pipeline
from pdf2epub.extract import Intermediate, WorkerTimeout
from pdf2epub.models import DocProfile, Lang, Route
from pdf2epub.ocr_prepass import PrepassResult
from pdf2epub.pipeline import convert_file, escalation, publish_name
from pdf2epub.validate import GateResult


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

    def flaky(pdf, route, force_ocr, cfg, workdir):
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

    def stub(pdf, route, force_ocr, cfg, workdir):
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

    def spy(pdf, route, force_ocr, cfg, workdir):
        routes.append(route)
        assert Path(pdf) != src  # the worker reads the prepass output, never the scan
        return stub_intermediate(workdir)

    monkeypatch.setattr(pipeline, "run_worker", spy)
    stub_happy_path(monkeypatch)
    res = convert_file(src, tmp_cfg)
    assert routes == [Route.TEXT] and res.ok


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

    def spy_book_meta(pdf, profile):
        seen.append(Path(pdf))
        return real_book_meta(pdf, profile)

    monkeypatch.setattr(pipeline, "book_meta", spy_book_meta)
    res = convert_file(src, tmp_cfg)
    assert res.ok
    assert seen and all(p == src for p in seen), f"metadata used {seen}, not {src}"
    assert all(p.name != "ocr.pdf" for p in seen)
