"""Pandoc EPUB3 packaging and book metadata (spec 7.5).

``build_epub`` shells out to the host pandoc with the exact flag list from the
plan: the chapter files in the order :func:`pdf2epub.postprocess.split_chapters`
returned them (never a glob, so the spine order is the splitter's order),
``-f html -t epub3 --toc --toc-depth=2``, and the reader stylesheet passed by
basename because pandoc resolves ``--css`` against its working directory.

That working directory is the chapters directory: chapters reference images by
bare filename (Task 7 rewrites ``src`` to the optimized name), so every image
that is not already next to the chapters is copied there first, otherwise
pandoc silently drops it from the book. The first image by name becomes the
cover, which is also why the copy happens before the cover is picked.

``book_meta`` reads what the PDF declares and falls back to the filename, so a
book always ships with a title pandoc can put on the title page: ``/Title`` and
``/Author`` count only when they hold non-blank text (Docling-authored PDFs
leave them null or whitespace), and an unreadable PDF falls back too rather
than failing a conversion that already extracted the text.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import NullObject

from pdf2epub.config import Config
from pdf2epub.models import DocProfile, Lang

PANDOC_PROG = "pandoc"
TOC_DEPTH = 2
#: Raster formats pandoc accepts for ``--epub-cover-image`` and inline use.
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


class PackageError(Exception):
    """pandoc exited non-zero, or there was nothing to package."""


@dataclass
class BookMeta:
    """Bibliographic metadata handed to pandoc as ``--metadata``."""

    title: str
    author: str | None
    lang: str


def book_meta(src_pdf: Path, profile: DocProfile, cfg: Config | None = None) -> BookMeta:
    """Return the book metadata for ``src_pdf`` as classified by ``profile``.

    When ``cfg`` carries CLI metadata overrides (``title_override`` /
    ``author_override`` / ``lang_override``), each one wins independently over
    the computed value; without them the result is exactly as before.
    """
    info = _pdf_info(src_pdf)
    meta = BookMeta(
        title=info.get("/Title") or src_pdf.stem,
        author=info.get("/Author") or None,
        lang="zh" if profile.lang in (Lang.ZH, Lang.MIXED) else "en",
    )
    if cfg is not None:
        if cfg.title_override:
            meta.title = cfg.title_override
        if cfg.author_override:
            meta.author = cfg.author_override
        if cfg.lang_override:
            meta.lang = cfg.lang_override
    return meta


def build_epub(
    chapter_files: list[Path],
    images_dir: Path,
    meta: BookMeta,
    css_path: Path,
    out_epub: Path,
) -> None:
    """Write ``out_epub`` from ``chapter_files`` with pandoc.

    Args:
        chapter_files: Chapters in spine order (the splitter's order, never a
            glob), so their parent is pandoc's working directory.
        images_dir: Where :func:`pdf2epub.images.optimize_images` wrote the
            optimized images; they are staged next to the chapters.
        meta: Bibliographic metadata for the OPF.
        css_path: Reader stylesheet, copied next to the chapters.
        out_epub: Destination book; its parent directory is created.

    Raises:
        PackageError: ``chapter_files`` was empty, the stylesheet is missing,
            pandoc is not on PATH, or pandoc exited non-zero.
    """
    if not chapter_files:
        raise PackageError("no chapter files to package")
    cwd = chapter_files[0].parent
    out = Path(out_epub).absolute()  # pandoc runs in ``cwd``, so the output must not be relative
    out.parent.mkdir(parents=True, exist_ok=True)
    _stage_images(images_dir, cwd)
    _stage_css(css_path, cwd)
    command = [
        PANDOC_PROG,
        *(str(path) for path in chapter_files),
        "-o",
        str(out),
        "-f",
        "html",
        "-t",
        "epub3",
        "--toc",
        f"--toc-depth={TOC_DEPTH}",
        "--css",
        css_path.name,
        "--metadata",
        f"title={meta.title}",
        "--metadata",
        f"lang={meta.lang}",
    ]
    if meta.author:
        command += ["--metadata", f"author={meta.author}"]
    cover = _cover_image(cwd)
    if cover is not None:
        command += ["--epub-cover-image", str(cover)]
    try:
        result = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)
    except FileNotFoundError as exc:  # pandoc is a host dependency, not a wheel
        raise PackageError(f"{PANDOC_PROG} not found on PATH; install pandoc") from exc
    if result.returncode != 0:
        raise PackageError(
            f"{PANDOC_PROG} exited {result.returncode}: {result.stderr.strip()[:500]}"
        )


def _pdf_info(src_pdf: Path) -> dict[str, str]:
    """Return the non-blank ``/Title`` and ``/Author`` of ``src_pdf``."""
    try:
        metadata = PdfReader(str(src_pdf)).metadata
    except (PdfReadError, OSError):
        return {}
    if metadata is None:
        return {}
    return {key: _text(metadata.get(key)) for key in ("/Title", "/Author")}


def _text(value: object) -> str:
    """Coerce a PDF metadata value to stripped text (null and bytes included)."""
    if value is None or isinstance(value, NullObject):
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    return str(value).strip()


def _stage_images(images_dir: Path, cwd: Path) -> None:
    """Copy images from ``images_dir`` into ``cwd`` so relative ``src`` resolves."""
    if not images_dir.is_dir():
        return
    for source in sorted(images_dir.iterdir()):
        target = cwd / source.name
        if source.suffix.lower() in IMAGE_SUFFIXES and source.is_file() and not target.exists():
            shutil.copy2(source, target)


def _stage_css(css_path: Path, cwd: Path) -> None:
    """Put the stylesheet next to the chapters, where pandoc looks for it."""
    if not css_path.is_file():
        raise PackageError(f"stylesheet not found: {css_path}")
    target = cwd / css_path.name
    if target.exists() and target.samefile(css_path):
        return
    shutil.copyfile(css_path, target)


def _cover_image(cwd: Path) -> Path | None:
    """Return the first image available to pandoc, or ``None`` if there is none."""
    images = sorted(
        path for path in cwd.iterdir() if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )
    return images[0] if images else None
