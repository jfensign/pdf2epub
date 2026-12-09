"""Tests for the ocrmypdf scan-route prepass.

Unit tests monkeypatch ``subprocess.run`` and assert the exact VERIFIED
command shape for ocrmypdf 17.4.2 on this host (no --skip-text, int
--oversample, repeated -l flags, no --clean, --optimize 1, -j 1).
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import fitz
import pytest
from pypdf import PdfReader

from pdf2epub.ocr_prepass import PrepassError, prepass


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

    out = prepass(Path("/x/a.pdf"), cfg, tmp_path, oversample=3.0)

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


def test_defaults_come_from_config(cfg, tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    prepass(Path("/x/a.pdf"), cfg, tmp_path)

    c = seen["cmd"]
    assert c[c.index("--oversample") + 1] == "2"  # cfg.oversample == 2.0 -> int
    assert "--skip-text" not in c
    assert "--clean" not in c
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


@pytest.fixture
def raster_only_pdf(tmp_path):
    """PDF whose only page is a 200-dpi raster of rendered text (no text layer)."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 100), "Scan target text for prepass test", fontsize=14)
    pix = page.get_pixmap(dpi=200)
    raster = doc.new_page(width=pix.width * 72 / 200, height=pix.height * 72 / 200)
    raster.insert_image(raster.rect, pixmap=pix)
    raster_text = raster.get_text("text")
    assert isinstance(raster_text, str) and raster_text.strip() == ""  # no text layer

    # Keep only the raster page as prepass input.
    out_doc = fitz.open()
    out_doc.insert_pdf(doc, from_page=1, to_page=1)
    path = tmp_path / "scan.pdf"
    out_doc.save(str(path))
    out_doc.close()
    doc.close()
    return path


@pytest.mark.integration
def test_prepass_produces_text_layer(raster_only_pdf, cfg, tmp_path):
    # langs=("eng",): this host's tesseract has only eng traineddata
    # (verified: tesseract --list-langs; no chi_sim.traineddata on disk).
    out = prepass(raster_only_pdf, replace(cfg, device="cpu"), tmp_path / "work", langs=("eng",))

    assert out.exists()
    text = "".join(p.extract_text() or "" for p in PdfReader(str(out)).pages)
    assert "Scan target text" in text
