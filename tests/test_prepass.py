"""Tests for the ocrmypdf scan-route prepass.

Unit tests monkeypatch ``subprocess.run`` and assert the exact VERIFIED
command shape for ocrmypdf 17.4.2 on this host (no --skip-text, int
--oversample, repeated -l flags, --optimize 1, -j 1), plus the fail-loud
contract: every prepass failure mode raises :class:`PrepassError` instead of
returning an un-OCRed pdf. ``--clean`` is the one host-dependent flag: it is
only passed when ``unpaper`` is on ``PATH``, so the assertions go through
:func:`ocrmypdf_flags` rather than a hard-coded list.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import fitz
import pytest
from pypdf import PdfReader

from pdf2epub import ocr_prepass
from pdf2epub.config import Config
from pdf2epub.ocr_prepass import PrepassError, ocrmypdf_flags, prepass


def _stub_unpaper(monkeypatch, present: bool) -> None:
    """Pin the ``unpaper`` probe so flag assertions do not depend on the host."""
    monkeypatch.setattr(
        ocr_prepass.shutil,
        "which",
        lambda prog: "/usr/bin/unpaper"
        if present and prog == ocr_prepass.UNPAPER_PROG
        else None,
    )


def _fake_run_factory(seen: dict):
    def fake_run(cmd, timeout=None, **kw):
        seen["cmd"] = [str(part) for part in cmd]
        seen["timeout"] = timeout
        Path(cmd[-1]).write_bytes(b"%PDF-1.7 fake")
        return subprocess.CompletedProcess(cmd, 0)

    return fake_run


def test_command_construction(cfg, tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))
    _stub_unpaper(monkeypatch, present=False)

    out, pages = prepass(Path("/x/a.pdf"), cfg, tmp_path, oversample=3.0)
    assert pages is None  # the faked output is a 13-byte stub, not a parseable pdf

    # Exact flag list verified against ocrmypdf 17.4.2 on this host.
    assert seen["cmd"] == [
        "ocrmypdf",
        "--output-type", "pdf",
        "--force-ocr",
        "--oversample", "3",
        "--deskew",
        "--jpeg-quality", "60",
        "--optimize", "1",
        "-j", "1",
        "-l", "eng",
        "-l", "chi_sim",
        "/x/a.pdf",
        str(tmp_path / "ocr.pdf"),
    ]
    assert seen["timeout"] == cfg.job_timeout_seconds
    assert out == tmp_path / "ocr.pdf"


def test_clean_flag_follows_unpaper_on_path():
    """``--clean`` needs unpaper: the image installs it, a bare host need not.

    The verified list is pinned for both branches, and the probe (``clean=None``)
    is checked against the stubbed PATH separately, so neither assertion depends on
    what happens to be installed here.
    """
    verified = [
        "--output-type", "pdf",
        "--force-ocr",
        "--oversample", "3",
        "--deskew",
        "--jpeg-quality", "60",
        "--optimize", "1",
        "-j", "1",
    ]
    assert ocrmypdf_flags("3", ("eng", "chi_sim"), clean=False) == verified + [
        "-l",
        "eng",
        "-l",
        "chi_sim",
    ]
    assert "--skip-text" not in ocrmypdf_flags("3", (), clean=False)
    after_deskew = verified.index("--deskew") + 1
    assert ocrmypdf_flags("3", (), clean=True)[:after_deskew] == verified[:after_deskew]
    assert ocrmypdf_flags("3", (), clean=True)[after_deskew] == "--clean"


def test_clean_flag_probe_reads_path(monkeypatch):
    """With no explicit ``clean``, the flag tracks ``shutil.which('unpaper')``."""
    _stub_unpaper(monkeypatch, present=False)
    assert "--clean" not in ocrmypdf_flags("3", ())
    _stub_unpaper(monkeypatch, present=True)
    assert "--clean" in ocrmypdf_flags("3", ())


def test_defaults_come_from_config(cfg, tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    prepass(Path("/x/a.pdf"), cfg, tmp_path)

    c = seen["cmd"]
    assert c[c.index("--oversample") + 1] == "2"  # cfg.oversample == 2.0 -> int
    assert "--skip-text" not in c
    assert ("--clean" in c) == (shutil.which("unpaper") is not None)
    langs = [c[i + 1] for i, p in enumerate(c) if p == "-l"]
    assert langs == list(cfg.ocr_languages)


def test_langs_whitespace_tolerated(cfg, tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    prepass(Path("/x/a.pdf"), cfg, tmp_path, langs=(" eng , chi_sim ",))

    c = seen["cmd"]
    assert c.count("-l") == 2
    li = [i for i, p in enumerate(c) if p == "-l"]
    assert c[li[0] + 1] == "eng"
    assert c[li[1] + 1] == "chi_sim"


def test_empty_langs_omit_l_flags(cfg, tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    prepass(Path("/x/a.pdf"), cfg, tmp_path, langs=("", "  "))

    assert "-l" not in seen["cmd"]


def test_nonzero_raises(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(["ocrmypdf"], 2, stderr="no pages"),
    )
    with pytest.raises(PrepassError):
        prepass(Path("/x/a.pdf"), cfg, tmp_path)


def test_nonzero_message_has_stderr_tail(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(["ocrmypdf"], 2, stderr="bad input file"),
    )
    with pytest.raises(PrepassError, match="bad input file"):
        prepass(Path("/x/a.pdf"), cfg, tmp_path)


def test_missing_binary_raises_prepass_error(cfg, tmp_path, monkeypatch):
    """No ``ocrmypdf`` on PATH must fail loudly, never return ``src``."""
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory: 'ocrmypdf'")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(PrepassError, match="ocrmypdf"):
        prepass(Path("/x/a.pdf"), cfg, tmp_path)


def test_timeout_raises_prepass_error(cfg, tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=float(cfg.job_timeout_seconds))

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(PrepassError, match="timed out"):
        prepass(Path("/x/a.pdf"), cfg, tmp_path)


def test_missing_output_raises_prepass_error(cfg, tmp_path, monkeypatch):
    """Exit 0 that wrote nothing is a failure, not a silent pass-through."""
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0)
    )
    with pytest.raises(PrepassError, match="output"):
        prepass(Path("/x/a.pdf"), cfg, tmp_path / "work")


def test_empty_output_raises_prepass_error(cfg, tmp_path, monkeypatch):
    """A zero-byte ``ocr.pdf`` (disk full / killed child) must raise too."""

    def fake_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(PrepassError, match="output"):
        prepass(Path("/x/a.pdf"), cfg, tmp_path / "work")


def test_cfg_ocr_languages_drive_l_flags(tmp_path):
    """A real ``Config(ocr_languages=("eng",))`` must not emit ``-l chi_sim``.

    Guards against the language list ever being hardcoded again: the argv is
    built from the passed config, whose default is ``("eng", "chi_sim")``.
    """
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = [str(part) for part in cmd]
        Path(cmd[-1]).write_bytes(b"%PDF-1.7 fake")
        return subprocess.CompletedProcess(cmd, 0)

    real_cfg = Config(
        inbox=tmp_path,
        library=tmp_path,
        quarantine=tmp_path,
        work=tmp_path,
        db=tmp_path / "jobs.sqlite3",
        ocr_languages=("eng",),
    )

    saved_run = subprocess.run
    subprocess.run = fake_run
    try:
        prepass(Path("/x/a.pdf"), real_cfg, tmp_path)
    finally:
        subprocess.run = saved_run

    c = seen["cmd"]
    assert "-l" in c and c[c.index("-l") + 1] == "eng"
    assert c.count("-l") == 1
    assert "chi_sim" not in c


SCAN_MARKER = "Scan target text for prepass test"


def _raster_page(doc: fitz.Document, text: str) -> None:
    """Append a page that is only a 200-dpi raster of ``text`` (no text layer)."""
    src = doc.new_page(width=612, height=792)
    src.insert_text((72, 100), text, fontsize=14)
    pix = src.get_pixmap(dpi=200)
    src.set_rotation(0)
    doc.delete_page(-1)
    page = doc.new_page(width=pix.width * 72 / 200, height=pix.height * 72 / 200)
    page.insert_image(page.rect, pixmap=pix)


@pytest.fixture
def raster_scan_pdf(tmp_path):
    """Two-page PDF: page 1 blank raster, page 2 raster of :data:`SCAN_MARKER`.

    Both pages are verified to carry no extractable text, so any text layer
    in the prepass output can only come from OCR.
    """
    doc = fitz.open()
    _raster_page(doc, "")
    _raster_page(doc, SCAN_MARKER)
    for i in range(doc.page_count):
        page_text = doc[i].get_text("text")
        assert isinstance(page_text, str) and page_text.strip() == ""  # no text layer
    path = tmp_path / "scan.pdf"
    doc.save(str(path))
    doc.close()
    return path


@pytest.mark.integration
def test_prepass_produces_text_layer(raster_scan_pdf, cfg, tmp_path):
    # langs=("eng",) is a hard requirement, not decoration: this host's
    # tesseract ships eng only (``tesseract --list-langs`` -> eng, osd), so
    # the config default ("eng", "chi_sim") makes ocrmypdf exit 3. See
    # test_missing_chi_sim_traineddata_is_a_real_constraint below.
    src = raster_scan_pdf
    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()
    out, pages = prepass(src, replace(cfg, device="cpu"), tmp_path / "work", langs=("eng",))

    assert out.exists()
    assert pages == len(PdfReader(str(out)).pages)
    assert out != src
    assert out.parent == tmp_path / "work"
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_hash  # input untouched

    out_pages = [p.extract_text() or "" for p in PdfReader(str(out)).pages]
    src_text = "".join(p.extract_text() or "" for p in PdfReader(str(src)).pages)
    assert src_text.strip() == ""  # input had no text layer at all
    assert SCAN_MARKER in out_pages[1]  # the marker lives on page 2


@pytest.mark.integration
def test_missing_chi_sim_traineddata_is_a_real_constraint(raster_scan_pdf, cfg, tmp_path):
    """Proves the ``langs=("eng",)`` override above is not a vacuous guard.

    Skipping is only honest while ``chi_sim.traineddata`` really is absent;
    if a host installs it, this test skips instead of lying.
    """
    tesseract = shutil.which("tesseract")
    if not tesseract:
        pytest.skip("tesseract is absent; guard is not exercised")
    listed = subprocess.run(
        [tesseract, "--list-langs"], check=False, capture_output=True, text=True
    ).stdout
    if "chi_sim" in listed:
        pytest.skip("host tesseract has chi_sim; guard is not exercised")

    with pytest.raises(PrepassError):
        prepass(raster_scan_pdf, replace(cfg, device="cpu"), tmp_path / "work")
