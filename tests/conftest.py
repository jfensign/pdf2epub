"""Shared fixtures: import path, Config, and synthetic PDF builders."""

import os
import sys
from pathlib import Path

import fitz
import pytest
from pypdf import PdfWriter

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_SENTENCE = (
    "The quick brown fox jumps over the lazy dog while the cat sleeps "
    "and the birds sing loudly outside the window of the old library. "
)

_ZH_SENTENCE = (
    "这是一个用于测试的中文句子，它包含了很多汉字，"
    "以便分类器能够正确地检测到中文语言并且选择合适的路由方式。 "
)

# Fallback CJK font so embedded Chinese text carries a ToUnicode map pypdf can read.
_CJK_FONT = next(
    (p for p in (
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ) if Path(p).exists()),
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
)


@pytest.fixture
def cfg(tmp_path):
    """Config with every directory and the database under ``tmp_path``."""
    from pdf2epub.config import Config

    env = {
        "PDF2EPUB_INBOX": str(tmp_path / "inbox"),
        "PDF2EPUB_LIBRARY": str(tmp_path / "library"),
        "PDF2EPUB_QUARANTINE": str(tmp_path / "quarantine"),
        "PDF2EPUB_WORK": str(tmp_path / "work"),
        "PDF2EPUB_DB": str(tmp_path / "work" / "jobs.sqlite3"),
    }
    return Config.from_env(env)


@pytest.fixture
def cfg_env(tmp_path, monkeypatch):
    """Point every ``PDF2EPUB_*`` env var at ``tmp_path`` dirs for ``Config.from_env()``."""
    for name, sub in (
        ("PDF2EPUB_INBOX", "inbox"),
        ("PDF2EPUB_LIBRARY", "library"),
        ("PDF2EPUB_QUARANTINE", "quarantine"),
        ("PDF2EPUB_WORK", "work"),
        ("PDF2EPUB_DB", "work/jobs.sqlite3"),
    ):
        monkeypatch.setenv(name, str(tmp_path / sub))
    return tmp_path


@pytest.fixture
def tmp_cfg(cfg):
    """``cfg`` with the inbox/library/quarantine/work directories created."""
    for path in (cfg.inbox, cfg.library, cfg.quarantine, cfg.work):
        path.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def png_factory():
    """Factory saving a PNG of ``(w, h)`` filled with random noise.

    Noise keeps the file poorly compressible so test images stay above
    ``keep_below_kb`` unless intentionally made tiny.
    """
    from PIL import Image

    def _make(path, w: int, h: int, mode: str = "RGB") -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        bands = 4 if mode == "RGBA" else 3
        im = Image.frombytes(mode, (w, h), os.urandom(w * h * bands))
        im.save(path, "PNG", compress_level=1)
        return path

    return _make


@pytest.fixture
def profile_stub():
    """Factory for a minimal :class:`DocProfile` with optional overrides.

    Defaults to the four-page English text-route profile from the Task 10
    brief; callers override single fields (``profile_stub(lang=Lang.ZH)``)
    instead of restating all seven.
    """
    from pdf2epub.models import DocProfile, Lang, Route

    def _make(**overrides):
        profile = DocProfile(
            pages=4,
            density_median=1500.0,
            raster_cov=0.0,
            column_score=0.0,
            lang=Lang.EN,
            route=Route.TEXT,
            metrics={},
        )
        for name, value in overrides.items():
            setattr(profile, name, value)
        return profile

    return _make


@pytest.fixture
def make_text_pdf():
    """Factory writing a single-column text PDF (English by default)."""

    def _make(path, pages: int = 4, text: str = _SENTENCE * 4) -> Path:
        path = Path(path)
        doc = fitz.open()
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            page.insert_textbox(fitz.Rect(60, 60, 535, 780), text, fontsize=11)
        doc.save(str(path))
        doc.close()
        return path

    return _make


@pytest.fixture
def make_twocol_pdf():
    """Factory writing a two-column PDF with a wide center gutter."""

    def _make(path, pages: int = 4) -> Path:
        path = Path(path)
        doc = fitz.open()
        line = _SENTENCE * 2
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            for top in range(60, 780, 26):
                page.insert_text((55, top), line[:48], fontsize=9)
                page.insert_text((360, top), line[:48], fontsize=9)
        doc.save(str(path))
        doc.close()
        return path

    return _make


@pytest.fixture
def make_scan_pdf():
    """Factory writing a PDF whose pages are full-page random-noise rasters."""

    def _make(path, pages: int = 4) -> Path:
        path = Path(path)
        doc = fitz.open()
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            width, height = 120, 170
            pix = fitz.Pixmap(fitz.csRGB, width, height, os.urandom(width * height * 3), 0)
            page.insert_image(page.rect, pixmap=pix)
        doc.save(str(path))
        doc.close()
        return path

    return _make


@pytest.fixture
def make_zh_pdf():
    """Factory writing a PDF full of Chinese characters."""

    def _make(path, pages: int = 2) -> Path:
        path = Path(path)
        doc = fitz.open()
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            page.insert_textbox(
                fitz.Rect(60, 60, 535, 780), _ZH_SENTENCE * 4, fontsize=12,
                fontname="droid", fontfile=_CJK_FONT,
            )
        doc.save(str(path))
        doc.close()
        return path

    return _make


@pytest.fixture
def make_encrypted_pdf():
    """Factory writing a password-protected PDF (user password ``x``)."""

    def _make(path):
        path = Path(path)
        src = fitz.open()
        page = src.new_page(width=595, height=842)
        page.insert_textbox(fitz.Rect(60, 60, 535, 780), _SENTENCE * 4, fontsize=11)
        tmp = path.with_suffix(".plain.pdf")
        src.save(str(tmp))
        src.close()
        writer = PdfWriter()
        writer.append(str(tmp))
        writer.encrypt("x")
        with path.open("wb") as handle:
            writer.write(handle)
        tmp.unlink()
        return path

    return _make
