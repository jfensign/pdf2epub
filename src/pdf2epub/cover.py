"""Extract the page-1 picture with pypdfium2 (no PDF object model needed).

pypdfium2 is the PDF backend already in the image, so this costs one page
inspection plus one render -- no full-document image parsing, and no PyMuPDF,
which the runtime image does not ship. Returns ``out_dir/page1-cover.jpg`` or
``None``; failures are logged and swallowed: a cover is never worth failing a
book over.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("pdf2epub")

#: Cover pictures whose on-page box is smaller than this (points; 1 pt = 1/72
#: in) on either side are logos or ornaments, not covers. 150 pt = 2.08 in,
#: above the largest decorative drop-cap (1.67 in) and below the smallest
#: genuine cover panel.
MIN_COVER_PT = 150.0

#: The embedded raster must cover at least this fraction of the rendered
#: page's long side. A publisher logo stored at 70 px stretched over a 1400 px
#: page scores 0.05; real scans (Redfern 751 px, Hanegraaff 648 px on the
#: same measure) score 0.46+.
MIN_RASTER_RATIO = 0.35

#: Standard deviation of page-1 luminance below which the page counts as an
#: empty title page: a real cover photograph is textured, not blank paper.
MIN_DETAIL_STDDEV = 25.0

#: Long-side pixel budget for the rasterized page: enough for any e-reader
#: cover, small enough that encoding stays cheap.
COVER_MAX_PX = 1400


def extract_page1_cover(pdf_path: Path, out_dir: Path) -> Path | None:
    """Return ``out_dir/page1-cover.jpg`` for ``pdf_path``'s page-1 picture.

    Page 1 must embed a picture that (a) occupies at least
    :data:`MIN_COVER_PT` on both page sides and (b) is a real raster, not a
    tiny logo stretched to look large (:data:`MIN_RASTER_RATIO` against the
    rendered page), and the rendered page must carry texture
    (:data:`MIN_DETAIL_STDDEV` luminance stddev). The page is rasterized at up
    to :data:`COVER_MAX_PX` px on the long side. ``None`` means no usable
    page-1 picture, or the PDF cannot be read.
    """
    import pypdfium2 as pdfium
    from PIL import ImageStat

    try:
        doc = pdfium.PdfDocument(str(pdf_path))
    except Exception:  # noqa: BLE001 - pdfium raises broadly on broken files
        log.warning("cover: cannot open %s", pdf_path.name)
        return None
    try:
        if len(doc) == 0:
            return None
        page = doc[0]
        wide = 0.0
        tall = 0.0
        raster_px = 0
        for obj in page.get_objects():
            if not isinstance(obj, pdfium.PdfImage):
                continue
            left, bottom, right, top = obj.get_bounds()
            if (right - left) >= MIN_COVER_PT and (top - bottom) >= MIN_COVER_PT:
                wide = right - left
                tall = top - bottom
                px_w, px_h = obj.get_px_size()
                raster_px = max(px_w, px_h)
                break
        if not wide:
            return None
        width, height = page.get_size()  # points
        if width <= 0 or height <= 0:
            return None
        scale = min(COVER_MAX_PX / max(width, height), 4.0)
        image = page.render(scale=scale).to_pil()
        if raster_px < MIN_RASTER_RATIO * max(image.width, image.height):
            return None
        if ImageStat.Stat(image.convert("L")).stddev[0] < MIN_DETAIL_STDDEV:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "page1-cover.jpg"
        image.convert("RGB").save(out, "JPEG", quality=90)
        return out
    except Exception:  # noqa: BLE001 - never fail a book over a cover
        log.warning("cover: page-1 extraction failed for %s", pdf_path.name)
        return None
    finally:
        doc.close()
