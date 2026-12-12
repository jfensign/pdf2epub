"""Cover extraction from the PDF itself.

pandoc's ``--epub-cover-image`` needs a real picture. Docling only exports
images it classifies as content figures, so scanned books -- where page 1
*is* the cover photograph -- produced covers picked from whichever figure
sorted first (often a publisher logo). This module reads the embedded image
off page 1 and hands the packager the actual front cover.

Every failure mode (missing file, corrupt PDF, no image, too-small image)
returns ``None``: the caller falls back to the figure-based heuristic, and a
cover is never worth failing a book over.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("pdf2epub")

#: Covers below this size (both dimensions) are logos or ornaments, not covers.
MIN_COVER_PX = 200


def extract_page1_cover(pdf_path: Path, out_dir: Path) -> Path | None:
    """Return ``out_dir/page1-cover.jpg`` for ``pdf_path``'s biggest page-1 image.

    Returns ``None`` when page 1 carries no embedded image at least
    :data:`MIN_COVER_PX` on both sides, or when the PDF cannot be read. Only
    the first page is parsed, so cost is independent of book length.
    """
    from pypdf import PdfReader

    try:
        reader = PdfReader(pdf_path)
        if not reader.pages:
            return None
        images = reader.pages[0].images  # raw embedded image payloads
    except Exception as exc:  # noqa: BLE001 - pypdf raises broadly on broken files
        log.warning("cover: cannot read page 1 of %s (%s)", pdf_path.name, exc)
        return None

    best: bytes | None = None
    best_area = 0
    for img in images:
        data = img.data
        if best is None or len(data) > best_area:
            candidate = _as_jpeg(data)
            if candidate is None:
                continue
            best, best_area = candidate, len(data)
    if best is None:
        return None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "page1-cover.jpg"
        out.write_bytes(best)
    except OSError as exc:
        log.warning("cover: cannot write %s (%s)", out_dir, exc)
        return None
    return out


def _as_jpeg(data: bytes) -> bytes | None:
    """Validate, size-gate, and re-encode a raster as JPEG; ``None`` if unusable."""
    import io

    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
            if width < MIN_COVER_PX or height < MIN_COVER_PX:
                return None
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            return buf.getvalue()
    except (
        Image.DecompressionBombError,
        Image.UnidentifiedImageError,
        OSError,
        ValueError,
    ):
        return None
