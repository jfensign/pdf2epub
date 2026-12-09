"""PDF profiler and route classifier (spec §7.2).

Pure-CPU profiling: pypdf for text density and validation, pdfplumber for
word x-positions (column detection) and placed raster images (coverage).
At most ``MAX_SAMPLE_PAGES`` evenly spaced pages are inspected per document.
"""

from __future__ import annotations

import math
import statistics
from pathlib import Path

import pdfplumber
from pypdf import PdfReader

from pdf2epub.config import Config
from pdf2epub.models import DocProfile, Lang, Route

# Routing thresholds (spec §7.2 starting points).
DENSITY_SCAN = 50.0  # median extracted chars/page below this -> scan route
RASTER_THRESH = 0.8  # raster page-area coverage above this -> scan route
COLUMN_THRESH = 0.6  # fraction of two-column pages at/above this -> layout
TEXT_RASTER_LAYOUT = 0.15  # raster coverage above this -> layout route
LOW_YIELD_CHARS_PER_PAGE = 100.0  # low-text signal reused by the pipeline (Task 13)

MAX_SAMPLE_PAGES = 12

_CJK_RATIO_MIN = 0.2
_ASCII_RATIO_MIN = 0.5
_GUTTER_WIDTH_RATIO = 0.10  # gutter must exceed 10 % of the page width
_CLUSTER_MIN_RATIO = 0.25  # each column cluster needs >= 25 % of word starts


class NotPdfError(Exception):
    """File is missing, unreadable, lacks a %PDF header, or fails to parse."""


class EncryptedPdfError(Exception):
    """PDF is encrypted and will not open with an empty password."""


def _sample_indices(pages: int, limit: int = MAX_SAMPLE_PAGES) -> list[int]:
    """Return up to ``limit`` evenly spaced zero-based page indices."""
    if pages <= 0:
        return []
    if pages <= limit:
        return list(range(pages))
    return sorted({round(i * (pages - 1) / (limit - 1)) for i in range(limit)})


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3040 <= cp <= 0x30FF  # hiragana + katakana
        or 0x3400 <= cp <= 0x4DBF  # CJK extension A
        or 0x4E00 <= cp <= 0x9FFF  # CJK unified ideographs
        or 0xF900 <= cp <= 0xFAFF  # CJK compatibility ideographs
    )


def _detect_lang(text: str) -> Lang:
    """Script-share language detection over extracted characters."""
    total = len(text)
    if total == 0:
        return Lang.OTHER
    cjk_ratio = sum(1 for ch in text if _is_cjk(ch)) / total
    ascii_ratio = sum(1 for ch in text if ch.isascii() and ch.isalpha()) / total
    if cjk_ratio > _CJK_RATIO_MIN and ascii_ratio > _ASCII_RATIO_MIN:
        return Lang.MIXED
    if cjk_ratio > _CJK_RATIO_MIN:
        return Lang.ZH
    if ascii_ratio > _ASCII_RATIO_MIN:
        return Lang.EN
    return Lang.OTHER


def _is_two_column(words: list[dict], page_width: float) -> bool:
    """True if word start-x values split into two clusters across a wide gutter."""
    xs = sorted(word["x0"] for word in words)
    n = len(xs)
    if n < 4:
        return False
    min_cluster = math.ceil(_CLUSTER_MIN_RATIO * n)
    gutter = _GUTTER_WIDTH_RATIO * page_width
    for i in range(min_cluster - 1, n - min_cluster):
        # A gutter is a gap between consecutive word starts with no start inside it.
        if xs[i + 1] - xs[i] > gutter:
            return True
    return False


def _raster_cov(page) -> float:
    """Placed raster area as a fraction of the page area (capped at 1.0)."""
    if not page.images:
        return 0.0
    page_area = page.width * page.height
    if page_area <= 0:
        return 0.0
    placed = sum(image["width"] * image["height"] for image in page.images)
    return min(placed / page_area, 1.0)


def _open_reader(path: Path) -> PdfReader:
    """Validate the %PDF header and open with pypdf, mapping failures to our errors."""
    try:
        with path.open("rb") as handle:
            header = handle.read(1024)
    except OSError as exc:
        raise NotPdfError(f"cannot read {path}: {exc}") from exc
    if not header.startswith(b"%PDF"):
        raise NotPdfError(f"{path} is not a PDF (missing %PDF header)")

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                opened = reader.decrypt("")
            except Exception as exc:
                raise EncryptedPdfError(f"{path} is encrypted: {exc}") from exc
            if not opened:
                raise EncryptedPdfError(f"{path} is encrypted (empty password rejected)")
        # Touch the page tree so malformed bodies fail here, not mid-profile.
        _ = len(reader.pages)
    except (NotPdfError, EncryptedPdfError):
        raise
    except Exception as exc:
        raise NotPdfError(f"{path} is not a readable PDF: {exc}") from exc
    return reader


def profile_pdf(path: Path, cfg: Config) -> DocProfile:
    """Profile a PDF and choose a route; raises NotPdfError/EncryptedPdfError.

    Samples at most ``MAX_SAMPLE_PAGES`` evenly spaced pages. ``cfg.force_route``
    overrides the decided route but still requires a readable, unencrypted PDF.
    """
    path = Path(path)
    reader = _open_reader(path)
    pages = len(reader.pages)
    indices = _sample_indices(pages)

    texts: list[str] = []
    for i in indices:
        try:
            texts.append(reader.pages[i].extract_text() or "")
        except Exception:  # noqa: BLE001
            texts.append("")

    density_median = float(statistics.median(len(t) for t in texts)) if texts else 0.0

    try:
        with pdfplumber.open(path) as pdf:
            two_col_pages = 0
            coverages: list[float] = []
            for i in indices:
                if i >= len(pdf.pages):
                    continue
                page = pdf.pages[i]
                if _is_two_column(page.extract_words(), page.width):
                    two_col_pages += 1
                coverages.append(_raster_cov(page))
    except Exception as exc:
        raise NotPdfError(f"{path} is not a readable PDF: {exc}") from exc

    raster_cov = float(statistics.median(coverages)) if coverages else 0.0
    column_score = two_col_pages / len(indices) if indices else 0.0

    if density_median < DENSITY_SCAN or raster_cov > RASTER_THRESH:
        route = Route.SCAN
    elif column_score >= COLUMN_THRESH or raster_cov > TEXT_RASTER_LAYOUT:
        route = Route.LAYOUT
    else:
        route = Route.TEXT

    if cfg.force_route is not None:
        route = cfg.force_route

    return DocProfile(
        pages=pages,
        density_median=density_median,
        raster_cov=raster_cov,
        column_score=column_score,
        lang=_detect_lang("".join(texts)),
        route=route,
        metrics={
            "density_median": density_median,
            "raster_cov": raster_cov,
            "column_score": column_score,
            "low_yield": density_median < LOW_YIELD_CHARS_PER_PAGE,
        },
    )
