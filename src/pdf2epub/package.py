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
cover, which is also why the copy happens before the cover is picked. After
pandoc finishes, :func:`_relocate_media` rewrites the container so every
raster asset ships at ``media/<basename>`` (parity §3) with all references
rewritten to match.

``book_meta`` reads what the PDF declares and falls back to the filename, so a
book always ships with a title pandoc can put on the title page: ``/Title`` and
``/Author`` count only when they hold non-blank text (Docling-authored PDFs
leave them null or whitespace), and an unreadable PDF falls back too rather
than failing a conversion that already extracted the text.
"""

from __future__ import annotations

import html
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.parse
import warnings
import zipfile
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
    cover_image: Path | None = None,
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
        cover_image: Explicit cover (e.g. the PDF's page-1 picture); wins over
            the figure-based fallback when the file exists.

    Raises:
        PackageError: ``chapter_files`` was empty, the stylesheet is missing,
            pandoc is not on PATH, or pandoc exited non-zero.
    """
    if not chapter_files:
        raise PackageError("no chapter files to package")
    cwd = chapter_files[0].parent
    out = Path(out_epub).absolute()  # pandoc runs in ``cwd``, so the output must not be relative
    out.parent.mkdir(parents=True, exist_ok=True)
    _scrub_control_chars(chapter_files)
    _dedupe_heading_slugs(chapter_files, meta.title)
    _neutralize_external_hrefs(chapter_files)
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
        # pandoc resolves relative media against $PWD, not --input-file's dir,
        # so staged images under an 'images/' prefix are only found if the
        # chapter dir is on the resource path (E2E: RSC-007 dangling refs).
        f"--resource-path={cwd}{os.pathsep}{cwd / '.'}",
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
    if cover_image is not None and cover_image.is_file():
        staged = cwd / cover_image.name
        if not staged.exists():
            shutil.copy2(cover_image, staged)
        command += ["--epub-cover-image", str(staged)]
    else:
        cover = _cover_image(cwd, _referenced_images(chapter_files))
        if cover is not None and _looks_like_cover(cover):
            command += ["--epub-cover-image", str(cover)]
    try:
        result = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)
    except FileNotFoundError as exc:  # pandoc is a host dependency, not a wheel
        raise PackageError(f"{PANDOC_PROG} not found on PATH; install pandoc") from exc
    if result.returncode != 0:
        raise PackageError(
            f"{PANDOC_PROG} exited {result.returncode}: {result.stderr.strip()[:500]}"
        )
    try:
        _relocate_media(out)
    except (OSError, zipfile.BadZipFile) as exc:  # never lose a valid book to the layout pass
        warnings.warn(f"media layout pass skipped: {exc}", stacklevel=2)
    try:
        _ensure_nav_toc(out)
    except (OSError, zipfile.BadZipFile) as exc:  # a bare <ol/> would fail the gate
        warnings.warn(f"TOC fallback pass skipped: {exc}", stacklevel=2)


def _pandoc_slug(text: str) -> str:
    """Approximate pandoc's autoIdentifier: ASCII words joined by hyphens.

    Non-ASCII letters are dropped here, so a heading that slugs to the empty
    string is left to pandoc's own fallback rather than renamed by us.
    """
    words = re.findall(r"[a-z0-9_\-]+", unicodedata.normalize("NFKD", text).casefold())
    return "-".join(words).strip("-")


#: One heading, capturing its attributes and inner HTML.
_HEADING_TAG_RE = re.compile(
    r"""<h([1-6])\b((?:[^>"']|"[^"]*"|'[^']*')*)>(.*?)</h\1>""",
    re.IGNORECASE | re.DOTALL,
)

#: An ``id`` attribute inside a heading's tag.
_HEADING_ID_ATTR_RE = r'\bid=\s*(?:"([^"]*)"|\'([^\']*)\')'


def _heading_slugs(html_text: str) -> list[tuple[int, str, bool]]:
    """Return ``(start, slug, has_explicit_id)`` for every heading, in order.

    The offset is the position of the ``<hN`` tag so a caller can splice an
    ``id`` attribute into it. Slug computation mirrors :func:`_pandoc_slug`.
    """
    found: list[tuple[int, str, bool]] = []
    for match in _HEADING_TAG_RE.finditer(html_text):
        attrs, inner = match.group(2), match.group(3)
        explicit = re.search(_HEADING_ID_ATTR_RE, attrs, re.IGNORECASE)
        if explicit:
            value = explicit.group(1) or explicit.group(2) or ""
            found.append((match.start(), value.lower(), True))
        else:
            text = html.unescape(re.sub(r"<[^>]+>", " ", inner))
            found.append((match.start(), _pandoc_slug(text), False))
    return found


def _collision_slugs(all_slugs: list[list[tuple[int, str, bool]]], title_slug: str) -> set[str]:
    """Slug classes pandoc would ship twice, per :func:`_dedupe_heading_slugs`."""
    explicit: set[str] = set()
    text_counts: dict[str, int] = {}
    for slugs in all_slugs:
        for _, slug, is_explicit in slugs:
            if is_explicit:
                explicit.add(slug)
            elif slug:
                text_counts[slug] = text_counts.get(slug, 0) + 1
    return {
        slug
        for slug, count in text_counts.items()
        if slug == title_slug or slug in explicit or count > 1
    }


def _claim_slug(slug: str, taken: set[str]) -> str:
    """Return ``slug`` suffixed until unseen, registering the winner in ``taken``."""
    candidate = slug
    counter = 0
    while candidate in taken:
        counter += 1
        candidate = f"{slug}-{counter}"
    taken.add(candidate)
    return candidate


def _scrub_control_chars(chapter_files: list[Path]) -> None:
    """Strip XML-illegal codepoints from the chapters pandoc is about to read.

    The extraction worker already scrubs its export (``worker.scrub_control_
    chars``); this is the package-boundary backstop, because pandoc copies
    such codepoints into its XHTML verbatim and one \x03 then costs the whole
    book a FATAL(RSC-016). Rewrites a chapter in place only when it is dirty.
    """
    from pdf2epub.worker import scrub_control_chars

    for path in chapter_files:
        try:
            html_text = path.read_text(encoding="utf-8")
        except OSError:  # pandoc will report an unreadable chapter itself
            continue
        cleaned = scrub_control_chars(html_text)
        if cleaned != html_text:
            path.write_text(cleaned, encoding="utf-8")


_EXTERNAL_HREF_RE = re.compile(
    r'<a\b[^>]*?\bhref=(["\'])([^"\']*)\1[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _demote_external_anchor(match: re.Match) -> str:
    url = match.group(2)
    # A scheme-bearing href is a legal external reference in EPUB 3.
    if not url.lower().startswith("www."):
        return match.group(0)
    return f'<span class="external">{match.group(3)}</span>'


def _neutralize_external_hrefs(chapter_files: list[Path]) -> None:
    """Demote schemeless ``www.`` anchors in the chapters to plain text.

    A URL printed as plain text in a page (publisher colophons like
    ``www.continuumbooks.com``) survives extraction as ``<a href=...>``, and
    pandoc copies such an href verbatim into the spine XHTML, where epubcheck
    resolves it against the package: Referenced resource
    "EPUB/text/www.continuumbooks.com" could not be found (RSC-007) — one
    bare-domain link failed the whole Deleuze book. A scheme-bearing href is a
    legal external reference, so only the schemeless ``www.`` form is demoted;
    the whole anchor is replaced (keeping its inner content), never just the
    opening tag, or the leftover ``</a>`` would break the XHTML. Rewrites a
    chapter in place only when it matched.
    """
    for path in chapter_files:
        try:
            html_text = path.read_text(encoding="utf-8")
        except OSError:  # pandoc will report an unreadable chapter itself
            continue
        cleaned = _EXTERNAL_HREF_RE.sub(_demote_external_anchor, html_text)
        if cleaned != html_text:
            path.write_text(cleaned, encoding="utf-8")


def _dedupe_heading_slugs(chapter_files: list[Path], title: str) -> None:
    """Give every heading whose slug collides an explicit unique ``id``.

    Pandoc derives a section's ``id`` from the heading *text*, and it copies
    any explicit ``id`` verbatim without the ``-1`` uniquifier. When input's
    first content precedes any heading (front matter), pandoc also synthesises
    a wrapper section whose ``id`` is the slug of the book title metadata. A
    page header repeating the title (a running head the extractor kept as a
    heading) then produced two identical ids and epubcheck rejected the book
    (RSC-005: Duplicate ID). Claiming a colliding slug with an explicit ``id``
    before pandoc runs removes the synthesis collision; other duplicates
    (the same slug in two headings, or a text slug equal to an explicit id)
    ship unique ids because claiming the first occurrence excludes it from
    pandoc's ``-1`` renaming, which then renames only the later ones.
    """
    title_slug = _pandoc_slug(title)
    all_slugs: list[list[tuple[int, str, bool]]] = []
    texts: list[str] = []
    for path in chapter_files:
        try:
            html_text = path.read_text(encoding="utf-8")
        except OSError:  # a chapter pandoc cannot read is pandoc's problem to report
            html_text = ""
        texts.append(html_text)
        all_slugs.append(_heading_slugs(html_text) if html_text else [])

    collisions = _collision_slugs(all_slugs, title_slug)
    if not collisions:
        return

    explicit_ids = {slug for slugs in all_slugs for _, slug, e in slugs if e}
    taken = explicit_ids | ({title_slug} if title_slug else set())
    for path, html_text, slugs in zip(chapter_files, texts, all_slugs):
        if not html_text:
            continue
        claimed: set[str] = set()
        inserts: list[tuple[int, str]] = []
        for offset, slug, is_explicit in slugs:
            if is_explicit or not slug or slug not in collisions or slug in claimed:
                continue
            claimed.add(slug)
            inserts.append((offset, _claim_slug(slug, taken)))
        if not inserts:
            continue
        for offset, candidate in reversed(inserts):
            tag_end = html_text.index(">", offset)
            html_text = html_text[:tag_end] + f' id="{candidate}"' + html_text[tag_end:]
        path.write_text(html_text, encoding="utf-8")


#: The empty table-of-contents list pandoc emits when the book has no headings.
_EMPTY_TOC_OL_RE = re.compile(r'(<nav\b[^>]*epub:type="toc"[^>]*>.*?)(<ol\b[^>]*/>|<ol\b[^>]*>\s*</ol>)', re.DOTALL)
_DC_TITLE_RE = re.compile(r"<dc:title[^>]*>(.*?)</dc:title>", re.DOTALL)
_ITEM_RE = re.compile(r'<item\b[^>]*?id="([^"]+)"[^>]*?href="([^"]+)"[^>]*/?>')
_ITEMREF_RE = re.compile(r'<itemref\b[^>]*idref="([^"]+)"')
_NAVISH_HREF_RE = re.compile(r"(?:^|/)nav\.x?html$|\.ncx$", re.IGNORECASE)


def _ensure_nav_toc(out_epub: Path) -> None:
    """Give an empty TOC nav one entry so EPUBCheck accepts the book.

    Pandoc renders ``<ol class="toc" />`` when the source HTML has no
    headings, which fails the gate (RSC-005: ``element "ol" incomplete;
    missing required element "li"``) and quarantines every heading-less PDF.
    Inserts one ``<li>`` linking the first spine document, labelled with the
    book title. Only fires when the toc ``<ol>`` is empty; a container
    without a nav file round-trips untouched.
    """
    out_epub = Path(out_epub)
    if not out_epub.is_file():  # monkeypatched-subprocess tests fake pandoc output away
        return
    with zipfile.ZipFile(out_epub) as source:
        infos = source.infolist()
        names = [info.filename for info in infos]
        nav_name = next((n for n in names if n.lower().endswith("nav.xhtml")), None)
        opf_name = next((n for n in names if n.lower().endswith(".opf")), None)
        if nav_name is None or opf_name is None:
            return
        nav = source.read(nav_name).decode("utf-8", "replace")
        match = _EMPTY_TOC_OL_RE.search(nav)
        if match is None:
            return
        opf = source.read(opf_name).decode("utf-8", "replace")
        href = _first_spine_href(opf)
        if href is None:
            return
        title = _DC_TITLE_RE.search(opf)
        label = html.escape(html.unescape(title.group(1)).strip() or "Contents") if title else "Contents"
        base = posixpath.dirname(opf_name)
        rel = posixpath.relpath(posixpath.normpath(posixpath.join(base, href)), posixpath.dirname(nav_name) or "")
        # Replace the empty <ol> wholesale with a populated one: dropping the
        # <ol> and leaving a bare <li> inside <nav> is its own RSC-005 error.
        attrs = re.match(r"<ol\b([^>]*?)\s*/?>", match.group(2))
        fixed = (
            nav[: match.end(1)]
            + f"<ol{attrs.group(1) if attrs else ''}><li><a href=\"{rel}\">{label}</a></li></ol>"
            + nav[match.end(2) :]
        )
        payloads = {info.filename: source.read(info.filename) for info in infos}
        payloads[nav_name] = fixed.encode("utf-8")
    tmp_fd, tmp_name = tempfile.mkstemp(dir=out_epub.parent, prefix=".navtoc-", suffix=".tmp")
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(tmp_name, "w", zipfile.ZIP_DEFLATED) as target:
            for info in infos:  # entry order preserved
                target.writestr(info, payloads[info.filename])
        os.replace(tmp_name, out_epub)
    except BaseException:
        os.unlink(tmp_name)
        raise


def _first_spine_href(opf: str) -> str | None:
    """Href of the first spine document that is real content, not nav or ncx.

    Pandoc marks the nav item with ``properties="nav"``, so id-based matching
    alone is not enough: the nav itself has to be skipped by href.
    """
    items = dict(_ITEM_RE.findall(opf))
    for idref in _ITEMREF_RE.findall(opf):
        href = items.get(idref)
        if href and not _NAVISH_HREF_RE.search(href):
            return href
    return None


def _relocate_media(out_epub: Path) -> None:
    """Rewrite the finished epub so raster assets live under ``media/`` (parity §3).

    Pandoc embeds images under its own names (root basename or ``imageN.ext``
    depending on version). This rewrites the container in place: every raster
    entry moves to ``media/<basename>`` — collisions and pandoc's opaque
    ``imageN`` names resolve to ``media/<stem-of-referring-src>.<ext>`` where
    the referring src is the original bare name from the spine, else
    ``media/<old path with / → _>`` — and every reference to the old entry in
    XHTML, CSS and ``content.opf`` is rewritten to match. Mimetype/other
    entries are copied unchanged. Raises nothing: a container without images
    simply round-trips.
    """
    out_epub = Path(out_epub)
    if not out_epub.is_file():  # monkeypatched-subprocess tests fake pandoc output away
        return
    with zipfile.ZipFile(out_epub) as source:
        infos = source.infolist()
        names = [info.filename for info in infos]
        rename = _media_rename_map(names)
        if not rename:
            return
        payloads = {
            info.filename: _rewrite_refs(source.read(info.filename), info.filename, rename)
            for info in infos
        }
    tmp_fd, tmp_name = tempfile.mkstemp(dir=out_epub.parent, prefix=".relocate-", suffix=".tmp")
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(tmp_name, "w", zipfile.ZIP_DEFLATED) as target:
            for info in infos:  # entry order preserved; renamed media substitute in place
                data = payloads[info.filename]
                info.filename = rename.get(info.filename, info.filename)
                target.writestr(info, data)
        os.replace(tmp_name, out_epub)
    except BaseException:
        os.unlink(tmp_name)
        raise


#: Entry kinds whose quoted references may point at a relocated raster asset.
_TEXT_SUFFIXES = (".xhtml", ".html", ".css", ".opf", ".ncx")
_REF_RE = re.compile(r'((?:src|href)\s*=\s*)(["\'])([^"\'\s<>]+)\2')
_URL_RE = re.compile(r'(url\(\s*)(["\']?)([^"\'()\s]+)\2(\s*\))')


def _media_rename_map(names: list[str]) -> dict[str, str]:
    """Map every raster entry to its ``media/<basename>`` home; empty if none move.

    A pandoc-renamed entry (``fileN.jpg``) keeps its opaque stem: the original
    basename exists nowhere in the container to recover it from, so the
    fallback naming from the plan applies instead of guessing a reverse map.
    """
    taken = set(names)
    rename: dict[str, str] = {}
    for name in names:
        if not name.lower().endswith(tuple(IMAGE_SUFFIXES)):
            continue
        target = "media/" + posixpath.basename(name)
        if target == name:  # already at its parity home
            continue
        if target in taken or target in rename.values():
            target = "media/" + name.replace("/", "_")  # deterministic collision fallback
        rename[name] = target
    return rename


def _new_ref(value: str, base_dir: str, rename: dict[str, str]) -> str | None:
    """Return the rewritten reference for ``value`` read from ``base_dir``, or None."""
    path, hash_sep, fragment = value.partition("#")
    if not path or "://" in path or path.startswith(("/", "data:", "mailto:")):
        return None
    resolved = posixpath.normpath(posixpath.join(base_dir, path))
    moved = rename.get(resolved)
    if moved is None:
        return None
    return posixpath.relpath(moved, base_dir or ".") + hash_sep + fragment


def _rewrite_refs(data: bytes, name: str, rename: dict[str, str]) -> bytes:
    """Rewrite quoted ``src``/``href``/``url()`` references in one text entry."""
    if not name.lower().endswith(_TEXT_SUFFIXES):
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    base_dir = posixpath.dirname(name)

    def sub(match: re.Match) -> str:
        new = _new_ref(match.group(3), base_dir, rename)
        quote = match.group(2)
        return match.group(0) if new is None else f"{match.group(1)}{quote}{new}{quote}"

    def sub_url(match: re.Match) -> str:
        new = _new_ref(match.group(3), base_dir, rename)
        quote = match.group(2)
        if new is None:
            return match.group(0)
        return f"{match.group(1)}{quote}{new}{quote}{match.group(4)}"

    text = _URL_RE.sub(sub_url, text)
    return _REF_RE.sub(sub, text).encode("utf-8")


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
    """Copy images from ``images_dir`` into ``cwd`` so relative ``src`` resolves.

    Chapters reference images either bare (Task 7's ``apply_manifest``) or with
    the extraction's ``images/`` prefix, so each optimized image is staged both
    at the chapter-dir root and under ``images/``.
    """
    if not images_dir.is_dir():
        return
    for source in sorted(images_dir.iterdir()):
        if not (source.suffix.lower() in IMAGE_SUFFIXES and source.is_file()):
            continue
        for target in (cwd / source.name, cwd / "images" / source.name):
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)


def _stage_css(css_path: Path, cwd: Path) -> None:
    """Put the stylesheet next to the chapters, where pandoc looks for it."""
    if not css_path.is_file():
        raise PackageError(f"stylesheet not found: {css_path}")
    target = cwd / css_path.name
    if target.exists() and target.samefile(css_path):
        return
    shutil.copyfile(css_path, target)


def _referenced_images(chapter_files: list[Path]) -> frozenset[str]:
    """Basenames of every image the chapters actually reference via ``src``.

    Only raster extensions in :data:`IMAGE_SUFFIXES` count, so an ``href`` to
    some other file never qualifies. The scan is textual (the same regex shape
    the relocate pass uses) and matches on basename: the packager rewrites
    references at the basename level everywhere else.
    """
    referenced: set[str] = set()
    for path in chapter_files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # a chapter we cannot read simply contributes no references
            continue
        for match in re.finditer(r"""\bsrc\s*=\s*("[^"]*"|'[^']*')""", text, re.IGNORECASE):
            value = match.group(1).strip("\"'").partition("#")[0].partition("?")[0]
            if value.lower().endswith(tuple(IMAGE_SUFFIXES)):
                referenced.add(posixpath.basename(urllib.parse.unquote(value)))
    return frozenset(referenced)


def _looks_like_cover(path: Path) -> bool:
    """Gate the figure fallback: a cover must have cover-sized ink.

    The first-referenced-image heuristic happily picks a 52x52 publisher logo
    (observed on the Bull book), which reads as a broken cover on every
    device. An absent cover beats a wrong one: return ``False`` for rasters
    whose long side is under 300 px, and for unreadable files.
    """
    try:
        from PIL import Image

        with Image.open(path) as im:
            return max(im.size) >= 300
    except Exception:  # noqa: BLE001 - unreadable candidate: no cover, not a crash
        return False


def _cover_image(cwd: Path, referenced: frozenset[str] = frozenset()) -> Path | None:
    """Return pandoc's cover candidate, or ``None`` if there is none.

    The first referenced image by name wins. Unreferenced staged images (e.g.
    figure crops pandoc dropped) are considered only as a fallback: a cover
    pandoc embeds but no spine document references fails epubcheck RSC-007
    ("referenced resource ... could not be found"), which once quarantined an
    otherwise valid book. ``referenced`` defaults to empty so callers that
    have no chapters to scan keep the old fallback behaviour.
    """
    images = sorted(
        path for path in cwd.iterdir() if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )
    for path in images:
        if path.name in referenced:
            return path
    return images[0] if images else None
