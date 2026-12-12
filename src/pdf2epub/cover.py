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
    :data:`MIN_COVER_PX` on both sides, or when the PDF cannot be read.
    """
    try:  # distribution renamed pymupdf at 1.24; images ship both spellings
        import pymupdf
    except ImportError:  # pragma: no cover - pre-1.24 environments
        import fitz as pymupdf

    try:
        doc = pymupdf.open(pdf_path)
    except Exception:  # noqa: BLE001 - pymupdf raises broadly on broken files
        log.warning("cover: cannot open %s", pdf_path.name)
        return None
    try:
        if doc.page_count == 0:
            return None
        page = doc[0]
        best: tuple[int, object] | None = None  # (area, xref image)
        for ref in page.get_images(full=True):
            xref = ref[0]
            try:
                info = doc.extract_image(xref)
            except Exception:  # noqa: BLE001 - broken image stream
                continue
            width, height = info.get("width", 0), info.get("height", 0)
            if width < MIN_COVER_PX or height < MIN_COVER_PX:
                continue
            area = width * height
            if best is None or area > best[0]:
                best = (area, info["image"])
        if best is None:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "page1-cover.jpg"
        out.write_bytes(_as_jpeg(best[1]))
        return out
    finally:
        doc.close()


def _as_jpeg(data: bytes) -> bytes:
    """Re-encode any raster payload as JPEG so pandoc accepts it."""
    import io

    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return buf.getvalue()
