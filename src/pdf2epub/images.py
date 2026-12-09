"""Raster image optimization and inline ``data:`` URI externalization (spec 7.6).

Docling writes page images and table crops next to the HTML it exports. Large
rasters bloat the EPUB, so every file except docling's ``_tab*.png`` table
crops (which must stay byte-verbatim for readability) is downscaled to
``cfg.image_max_edge`` on its longest edge and re-encoded as JPEG at
``cfg.image_jpeg_quality``. Files already under ``cfg.keep_below_kb`` are
copied unchanged -- unless their longest edge still exceeds
``cfg.image_max_edge``, in which case the pixel cap wins and they are
downscaled (F1).

``externalize_data_uris`` decodes inline ``data:image/...;base64,`` URIs into
files so pandoc never sees them, and ``apply_manifest`` renames ``<img src>``
refs after ``optimize_images`` changed a file's extension.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, UnidentifiedImageError

if TYPE_CHECKING:
    from pdf2epub.config import Config

log = logging.getLogger(__name__)

# Default skip threshold when the Config in use has no ``keep_below_kb`` field
# (spec 7.6: images already under 100 KB are copied unchanged, not transcoded).
_DEFAULT_KEEP_BELOW_KB = 100

# Docling table crops (any basename matching the glob ``_tab*.png``):
# copy byte-verbatim. Matched against ``src.name`` so path separators cannot
# affect anchoring.
_TABLE_NAME_RE = re.compile(r"_tab[^/\\]*\.png\Z", re.IGNORECASE)

# ``inline-NN.ext`` files already present in an images_out directory (F4).
_INLINE_NAME_RE = re.compile(r"\Ainline-(\d+)\.[A-Za-z0-9]+\Z")

# ``src="data:..."`` attributes, preserving the leading whitespace and quote.
_DATA_URI_ATTR_RE = re.compile(
    r"""([ \t]*)src[ \t]*=[ \t]*(["'])(data:[^"']*)\2""",
    re.IGNORECASE,
)

# The image MIME types we externalize; anything else data: (fonts, svg) is dropped.
_IMAGE_DATA_URI_RE = re.compile(
    r"\Adata:image/(png|jpeg|jpg|gif|webp);base64,(?P<b64>.*)\Z",
    re.IGNORECASE | re.DOTALL,
)

# ``<img ... src="...">`` attributes for manifest rewriting.
_IMG_SRC_RE = re.compile(
    r"""(<img\b[^>]*?\bsrc[ \t]*=[ \t]*(["']))([^"']*)(\2)""",
    re.IGNORECASE,
)


def optimize_images(images_dir: Path, out_dir: Path, cfg: Config) -> dict[str, str]:
    """Optimize every raster in ``images_dir`` into ``out_dir``.

    Returns ``{original_name: new_name}``: table crops and files under
    ``keep_below_kb`` *whose dimensions already fit* ``image_max_edge`` map to
    a verbatim copy; everything else is downscaled (never enlarged) and
    re-encoded as JPEG with the same stem (``-1``, ``-2`` suffixes resolve
    output-stem collisions). Undecodable or decompression-bomb files are
    copied unchanged rather than crashing the pipeline.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    keep_below_bytes = getattr(cfg, "keep_below_kb", _DEFAULT_KEEP_BELOW_KB) * 1024
    manifest: dict[str, str] = {}
    claimed: set[str] = set()
    for src in sorted(p for p in images_dir.iterdir() if p.is_file()):
        name = src.name
        if _TABLE_NAME_RE.search(name):
            manifest[name] = _copy_verbatim(src, out_dir, name, claimed)
            continue
        transcode = src.stat().st_size >= keep_below_bytes
        if not transcode:
            # F1: the byte-skip must not preempt the pixel cap -- a tiny-file
            # image wider than image_max_edge is still downscaled.
            try:
                with Image.open(src) as im:
                    transcode = max(im.size) > cfg.image_max_edge
            except (
                Image.DecompressionBombError,
                UnidentifiedImageError,
                OSError,
                ValueError,
            ):
                transcode = False  # small and undecodable: verbatim copy
        if not transcode:
            manifest[name] = _copy_verbatim(src, out_dir, name, claimed)
            continue
        try:
            manifest[name] = _transcode(src, out_dir, cfg, claimed)
        except (
            Image.DecompressionBombError,
            UnidentifiedImageError,
            OSError,
            ValueError,
        ) as exc:
            target = _copy_verbatim(src, out_dir, name, claimed)  # F6: a write
            # failure propagates before we claim the copy succeeded
            log.warning("copying %s unchanged (%s)", name, exc)
            manifest[name] = target
    return manifest


def _copy_verbatim(src: Path, out_dir: Path, name: str, claimed: set[str]) -> str:
    """Copy ``src`` to a collision-free name in ``out_dir``; return that name."""
    target = _claim_target(out_dir, name, claimed)
    shutil.copy2(src, out_dir / target)
    return target


def _claim_target(out_dir: Path, desired: str, claimed: set[str]) -> str:
    """Reserve ``desired``, or ``stem-1.ext``, ``stem-2.ext``... on collision (F3)."""
    candidate = desired
    if candidate in claimed or (out_dir / candidate).exists():
        stem, suffix = Path(desired).stem, Path(desired).suffix
        index = 1
        while True:
            candidate = f"{stem}-{index}{suffix}"
            if candidate not in claimed and not (out_dir / candidate).exists():
                claimed.add(candidate)
                return candidate
            index += 1
    claimed.add(candidate)
    return candidate


def _transcode(src: Path, out_dir: Path, cfg: Config, claimed: set[str]) -> str:
    """Downscale (only) and re-save ``src`` as JPEG; return the new file name."""
    with Image.open(src) as im:
        im.load()  # force decode here so bombs/corruption raise inside the try
        width, height = im.size
        edge = cfg.image_max_edge
        if max(width, height) > edge:
            scale = edge / max(width, height)
            new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
            im = im.resize(new_size, Image.Resampling.LANCZOS)
        target = _claim_target(out_dir, src.stem + ".jpg", claimed)
        _flatten_on_white(im).save(out_dir / target, "JPEG", quality=cfg.image_jpeg_quality)
    return target


def _flatten_on_white(im: Image.Image) -> Image.Image:
    """Convert to RGB, compositing any alpha (or palette transparency) on white."""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def externalize_data_uris(html: str, images_out: Path) -> tuple[str, int]:
    """Decode inline ``data:image/...;base64,`` URIs into files under ``images_out``.

    Each image URI becomes ``inline-NN.ext`` (zero-padded, document order,
    continuing from any ``inline-*`` files already in ``images_out`` so
    repeated calls never overwrite) and its ``src`` is rewritten to that bare
    relative name. Non-image ``data:`` URIs (embedded fonts, svg), payloads
    that fail base64 decoding, and base64 that decodes to non-image bytes all
    get their ``src`` attribute dropped entirely. Returns
    ``(new_html, count_externalized)``.
    """
    images_out.mkdir(parents=True, exist_ok=True)
    next_index = _next_inline_index(images_out)
    externalized = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal next_index, externalized
        space, quote, value = match.group(1), match.group(2), match.group(3)
        image_uri = _IMAGE_DATA_URI_RE.match(value)
        if image_uri is None:
            return space  # non-image data: URI -> drop the src attribute
        try:
            data = base64.b64decode(image_uri.group("b64"), validate=False)
        except (binascii.Error, ValueError) as exc:
            log.warning("dropping undecodable data URI (%s)", exc)
            return space
        if not _looks_like_image(data):  # F5: valid base64, fake image -> drop
            log.warning("dropping data URI whose payload is not a decodable image")
            return space
        ext = image_uri.group(1).lower()
        if ext == "jpeg":
            ext = "jpg"
        name = f"inline-{next_index:02d}.{ext}"
        (images_out / name).write_bytes(data)
        next_index += 1
        externalized += 1
        return f"{space}src={quote}{name}{quote}"

    return _DATA_URI_ATTR_RE.sub(_replace, html), externalized


def _next_inline_index(images_out: Path) -> int:
    """First unused ``inline-NN`` index given files already in ``images_out`` (F4)."""
    highest = -1
    for path in images_out.iterdir():
        match = _INLINE_NAME_RE.match(path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _looks_like_image(data: bytes) -> bool:
    """True if Pillow recognizes and can verify ``data`` as an image (F5)."""
    try:
        with io.BytesIO(data) as buf:
            Image.open(buf).verify()
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError):
        return False
    return True


def apply_manifest(html: str, manifest: dict[str, str]) -> str:
    """Rewrite ``<img src>`` refs whose bare file name is a manifest key."""

    def _replace(match: re.Match[str]) -> str:
        prefix, quote, value = match.group(1), match.group(2), match.group(3)
        name = value.rsplit("/", 1)[-1]
        new_name = manifest.get(name)
        if new_name is None or new_name == name:
            return match.group(0)
        if "/" in value:
            new_name = value.rsplit("/", 1)[0] + "/" + new_name
        return f"{prefix}{new_name}{quote}"  # prefix already ends with the open quote

    return _IMG_SRC_RE.sub(_replace, html)
