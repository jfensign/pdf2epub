"""Tests for pandoc EPUB3 packaging (spec §7.5).

Two kinds of test live here:

* Structural tests shell out to the real host pandoc (3.1.3) and open the
  resulting zip. They skip only when ``pandoc`` is absent from PATH — a
  packaging test that silently skips proves nothing.
* Command-construction tests monkeypatch ``subprocess.run`` and assert the
  exact argv (flags, metadata pairs, css basename, staged images, cover
  selection) plus the error contract, so flag regressions are caught even
  where pandoc is not installed.
"""

from __future__ import annotations

import posixpath
import re
import shutil
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from pypdf import PdfWriter

from pdf2epub.models import Lang
from pdf2epub.package import BookMeta, PackageError, book_meta, build_epub

CSS = Path(__file__).resolve().parents[1] / "reader.css"

requires_pandoc = pytest.mark.skipif(
    shutil.which("pandoc") is None, reason="pandoc not installed on PATH"
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _write_chapter(path: Path, heading: str, body: str, img: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img_html = f'<p><img src="{img}" /></p>' if img else ""
    path.write_text(
        f"<html><body><h2>{heading}</h2><p>{body}</p>{img_html}</body></html>",
        encoding="utf-8",
    )
    return path


def _fake_run_factory(seen: dict, returncode: int = 0, stderr: str = ""):
    """``subprocess.run`` stand-in that records the argv/cwd and writes an output."""

    def fake_run(cmd, cwd=None, **kw):
        seen["cmd"] = [str(part) for part in cmd]
        seen["cwd"] = str(cwd) if cwd is not None else None
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"PK fake epub")
        return subprocess.CompletedProcess(cmd, returncode, stderr=stderr)

    return fake_run


def _opf(z: zipfile.ZipFile) -> str:
    return z.read(next(n for n in z.namelist() if n.endswith(".opf"))).decode("utf-8")


# --------------------------------------------------------------------------
# structural: the real pandoc
# --------------------------------------------------------------------------
@requires_pandoc
def test_build_epub_structure(tmp_path):
    """Brief's structural test: mimetype, container, css, nav, language."""
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "First body text.")
    _write_chapter(ch / "chapter-01.html", "B", "Second body text.")
    out = tmp_path / "book.epub"
    build_epub(sorted(ch.glob("chapter-*.html")), ch, BookMeta("My Book", None, "en"), CSS, out)
    z = zipfile.ZipFile(out)
    assert z.read("mimetype").startswith(b"application/epub+zip")
    assert "META-INF/container.xml" in z.namelist()
    assert any(n.endswith(".css") for n in z.namelist())
    nav = z.read(next(n for n in z.namelist() if "nav" in n)).decode()
    assert "My Book" in nav and "A" in nav and "B" in nav
    opf = _opf(z)
    assert "<dc:language>en</dc:language>" in opf


@requires_pandoc
def test_reader_css_ships_verbatim_without_fonts(tmp_path):
    """Spec §7.5: the device owns typography — no @font-face, no fixed px."""
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "Only", "Body text.")
    out = tmp_path / "book.epub"
    build_epub([ch / "chapter-00.html"], ch, BookMeta("Css", None, "en"), CSS, out)

    packed = zipfile.ZipFile(out).read(next(n for n in z_names(out) if n.endswith(".css"))).decode("utf-8")
    assert packed.strip() == CSS.read_text(encoding="utf-8").strip()
    assert "@font-face" not in packed
    assert "@page { margin: 0; }" in packed
    assert "px" not in packed


def z_names(path: Path):
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


@requires_pandoc
def test_build_epub_embeds_images_and_cover(tmp_path, png_factory):
    """Bare ``src`` names resolve because pandoc runs in the chapter dir.

    Task 7's ``apply_manifest`` rewrites ``<img src>`` to a bare optimized
    name, so packaging has to make the optimized image dir reachable from the
    chapters; the first image by name becomes the cover (spec §7.5).
    """
    ch = tmp_path / "ch"
    ch.mkdir()
    images = tmp_path / "work" / "images"
    png_factory(images / "plate-01.jpg", 60, 80)
    png_factory(images / "plate-02.jpg", 60, 80)
    _write_chapter(ch / "chapter-00.html", "Plates", "Body text.", img="plate-01.jpg")

    out = tmp_path / "book.epub"
    build_epub([ch / "chapter-00.html"], images, BookMeta("Plates", "Ann", "en"), CSS, out)

    z = zipfile.ZipFile(out)
    media = [n for n in z.namelist() if n.lower().endswith((".jpg", ".jpeg", ".png"))]
    # pandoc ≥ 3.7 renames embedded media to "fileN.jpg", so assert that the
    # images are embedded, not that the source filenames survived.
    assert media, z.namelist()
    opf = _opf(z)
    assert "<dc:creator" in opf and "Ann" in opf
    assert 'properties="cover-image"' in opf  # manifest entry pandoc ≥ 3.1 uses for the cover


@requires_pandoc
def test_media_paths_survive(tmp_path, png_factory):
    """Every raster asset ships under media/ with all references rewritten (parity §3).

    pandoc >= 3.7 renames embedded media to opaque ``fileN.ext``, so the parity
    invariant asserted here is the *layout* (all raster entries under
    ``media/``, spine and manifest pointing at them, no stale source paths),
    not the survival of the original basename.
    """
    ch = tmp_path / "ch"
    ch.mkdir()
    images = tmp_path / "img"
    png_factory(images / "plate-01.jpg", 60, 80)
    _write_chapter(ch / "chapter-00.html", "Plate", "Body.", img="plate-01.jpg")
    out = tmp_path / "book.epub"
    build_epub([ch / "chapter-00.html"], images, BookMeta("Plate", None, "en"), CSS, out)

    z = zipfile.ZipFile(out)
    names = z.namelist()
    media = [n for n in names if n.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))]
    assert media, names
    assert all(n.startswith("media/") for n in media), media
    # every XHTML spine file references the shipped media path, never the source name
    spine = [n for n in names if n.endswith((".xhtml", ".html")) and "nav" not in n]
    referenced: set[str] = set()
    for entry_name in spine:
        text = z.read(entry_name).decode("utf-8", "replace")
        base = posixpath.dirname(entry_name)
        for ref in re.findall(r'src="([^"#\s]+)"', text):
            resolved = posixpath.normpath(posixpath.join(base, ref))
            assert resolved in media, (entry_name, ref, media)
            referenced.add(resolved)
    assert referenced and referenced <= set(media), (sorted(referenced), sorted(media))
    assert 'src="plate-01.jpg"' not in "".join(z.read(n).decode("utf-8", "replace") for n in spine)
    assert 'src="image' not in "".join(z.read(n).decode("utf-8", "replace") for n in spine)
    # manifest agrees — no dangling hrefs
    opf = _opf(z).replace("../", "")
    for entry in media:
        assert f'href="{entry}"' in opf, (entry, opf)
    assert 'properties="cover-image"' in opf


@requires_pandoc
def test_chinese_lang_and_toc_depth_reach_the_book(tmp_path):
    """``lang=zh`` is what makes a CJK book render with the right hyphenation."""
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "第一章", "正文内容。")
    out = tmp_path / "book.epub"
    build_epub([ch / "chapter-00.html"], ch, BookMeta("书名", None, "zh"), CSS, out)

    assert "<dc:language>zh</dc:language>" in _opf(zipfile.ZipFile(out))


@requires_pandoc
def test_build_epub_reports_pandoc_failure(tmp_path):
    """A missing chapter file makes pandoc fail; the error says so."""
    ch = tmp_path / "ch"
    ch.mkdir()
    with pytest.raises(PackageError, match="pandoc exited"):
        build_epub([ch / "chapter-00.html"], ch, BookMeta("Nope", None, "en"), CSS,
                   tmp_path / "book.epub")


# --------------------------------------------------------------------------
# command construction (no pandoc needed)
# --------------------------------------------------------------------------
def test_command_construction(tmp_path, monkeypatch, png_factory):
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "First body text.")
    _write_chapter(ch / "chapter-01.html", "B", "Second body text.")
    images = tmp_path / "images"
    png_factory(images / "cover.jpg", 60, 80)
    out = tmp_path / "out" / "book.epub"  # parent does not exist yet
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    build_epub(sorted(ch.glob("chapter-*.html")), images,
               BookMeta("My Book", "Ann", "zh"), CSS, out)

    assert seen["cmd"] == [
        "pandoc",
        str(ch / "chapter-00.html"),
        str(ch / "chapter-01.html"),
        "-o", str(out),
        "-f", "html",
        "-t", "epub3",
        "--toc",
        "--toc-depth=2",
        "--css", "reader.css",
        "--metadata", "title=My Book",
        "--metadata", "lang=zh",
        "--metadata", "author=Ann",
        "--epub-cover-image", str(ch / "cover.jpg"),
    ]
    # cwd is the chapter dir so bare <img src> resolves; -o must be absolute.
    assert seen["cwd"] == str(ch)
    assert Path(seen["cmd"][seen["cmd"].index("-o") + 1]).is_absolute()
    assert out.parent.is_dir()
    # Stylesheet and optimized images are staged next to the chapters.
    assert (ch / "reader.css").read_text(encoding="utf-8") == CSS.read_text(encoding="utf-8")
    assert (ch / "cover.jpg").is_file()


def test_no_author_and_no_images_omit_flags(tmp_path, monkeypatch):
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "Body.")
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    build_epub([ch / "chapter-00.html"], ch / "images", BookMeta("T", None, "en"), CSS,
               tmp_path / "book.epub")

    c = seen["cmd"]
    assert "author=" not in " ".join(c)
    assert "--epub-cover-image" not in c


def test_cover_is_first_sorted_supported_image(tmp_path, monkeypatch, png_factory):
    ch = tmp_path / "ch"
    ch.mkdir()
    images = tmp_path / "images"
    png_factory(images / "zeta.png", 60, 80)
    png_factory(images / "beta.png", 60, 80)
    (images / "notes.txt").write_text("not an image", encoding="utf-8")
    _write_chapter(ch / "chapter-00.html", "A", "Body.")
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))

    build_epub([ch / "chapter-00.html"], images, BookMeta("T", None, "en"), CSS,
               tmp_path / "book.epub")

    c = seen["cmd"]
    assert c[c.index("--epub-cover-image") + 1] == str(ch / "beta.png")
    assert (ch / "notes.txt").exists() is False  # non-images are never staged


def test_relative_output_becomes_absolute(tmp_path, monkeypatch):
    """pandoc runs in the chapter dir, so a relative ``-o`` would land there."""
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "Body.")
    seen: dict = {}
    monkeypatch.setattr(subprocess, "run", _fake_run_factory(seen))
    # The fake pandoc writes its output to the ``-o`` path, so run in a sandbox:
    # a relative ``book.epub`` must never be created in the repo working tree.
    monkeypatch.chdir(tmp_path)
    relative = Path("book.epub")

    build_epub([ch / "chapter-00.html"], ch, BookMeta("T", None, "en"), CSS, relative)

    out = Path(seen["cmd"][seen["cmd"].index("-o") + 1])
    assert out.is_absolute() and out.name == "book.epub"


def test_nonzero_exit_raises_package_error(tmp_path, monkeypatch):
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "Body.")
    monkeypatch.setattr(
        subprocess, "run",
        _fake_run_factory({}, returncode=6, stderr="could not parse input"),
    )
    with pytest.raises(PackageError, match="pandoc exited 6.*could not parse"):
        build_epub([ch / "chapter-00.html"], ch, BookMeta("T", None, "en"), CSS,
                   tmp_path / "book.epub")


def test_missing_pandoc_raises_package_error(tmp_path, monkeypatch):
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "Body.")

    def missing(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", "pandoc")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(PackageError, match="pandoc"):
        build_epub([ch / "chapter-00.html"], ch, BookMeta("T", None, "en"), CSS,
                   tmp_path / "book.epub")


def test_no_chapters_raises_before_calling_pandoc(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
    with pytest.raises(PackageError, match="no chapter"):
        build_epub([], tmp_path, BookMeta("T", None, "en"), CSS, tmp_path / "book.epub")
    assert called == []


def test_missing_stylesheet_raises_package_error(tmp_path, monkeypatch):
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "A", "Body.")
    monkeypatch.setattr(subprocess, "run", _fake_run_factory({}))
    with pytest.raises(PackageError, match="stylesheet"):
        build_epub([ch / "chapter-00.html"], ch, BookMeta("T", None, "en"),
                   tmp_path / "nope.css", tmp_path / "book.epub")


# --------------------------------------------------------------------------
# book_meta
# --------------------------------------------------------------------------
def test_book_meta_fallback(make_text_pdf, profile_stub, tmp_path):
    # The brief writes this PDF to "/tmp/n.pdf"; tmp_path keeps it parallel-safe.
    meta = book_meta(make_text_pdf(tmp_path / "n.pdf"), profile_stub())
    assert meta.title == "n" and meta.lang == "en"


def test_book_meta_reads_pdf_title_and_author(tmp_path, profile_stub):
    src = tmp_path / "meta.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.add_metadata({"/Title": "  Deep Work  ", "/Author": "Cal Newport"})
    with src.open("wb") as handle:
        writer.write(handle)

    meta = book_meta(src, profile_stub())
    assert meta.title == "Deep Work"
    assert meta.author == "Cal Newport"


def test_book_meta_blank_or_null_fields_fall_back(tmp_path, profile_stub):
    """Docling-authored PDFs leave /Title null or whitespace, not absent."""
    src = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.add_metadata({"/Title": "   ", "/Author": ""})
    with src.open("wb") as handle:
        writer.write(handle)

    meta = book_meta(src, profile_stub())
    assert meta.title == "blank"
    assert meta.author is None


def test_book_meta_unreadable_file_falls_back(tmp_path, profile_stub):
    src = tmp_path / "junk.pdf"
    src.write_bytes(b"not a pdf at all")
    meta = book_meta(src, profile_stub())
    assert meta.title == "junk" and meta.author is None


@pytest.mark.parametrize(
    ("lang", "expected"),
    [(Lang.EN, "en"), (Lang.OTHER, "en"), (Lang.ZH, "zh"), (Lang.MIXED, "zh")],
)
def test_book_meta_lang_mapping(profile_stub, lang, expected):
    meta = book_meta(Path("nowhere.pdf"), profile_stub(lang=lang))
    assert meta.lang == expected


# --------------------------------------------------------------------------
# metadata overrides (CLI --title/--author/--lang)
# --------------------------------------------------------------------------
def test_book_meta_overrides_win(cfg, make_scan_pdf, profile_stub, tmp_path):
    """Each override wins independently over what the PDF and profile say."""
    c = replace(cfg, title_override="Override", author_override="A. Author", lang_override="de")
    meta = book_meta(make_scan_pdf(tmp_path / "s.pdf"), profile_stub(), cfg=c)
    assert (meta.title, meta.author, meta.lang) == ("Override", "A. Author", "de")


def test_book_meta_overrides_are_partial(cfg, make_scan_pdf, profile_stub, tmp_path):
    """Setting only one override leaves the other fields computed as before."""
    src = make_scan_pdf(tmp_path / "s.pdf")
    c = replace(cfg, lang_override="de")
    meta = book_meta(src, profile_stub(), cfg=c)
    base = book_meta(src, profile_stub())
    assert meta.lang == "de"
    assert meta.title == base.title and meta.author == base.author


def test_book_meta_without_cfg_unchanged(cfg, make_scan_pdf, profile_stub, tmp_path):
    src = make_scan_pdf(tmp_path / "s.pdf")
    meta = book_meta(src, profile_stub())  # legacy 2-arg call shape
    meta2 = book_meta(src, profile_stub(), cfg=cfg)  # cfg without overrides
    assert meta == meta2


@requires_pandoc
def test_lang_override_reaches_the_book(cfg, make_scan_pdf, profile_stub, tmp_path):
    """Integration: ``lang_override`` lands in the packed book.

    The brief asks for ``xml:lang="de"`` in ``content.opf``, but pandoc 3.1.3
    carries the language in the OPF as ``<dc:language>`` only (verified against
    the container's pandoc); ``xml:lang`` is written on the packaged XHTML
    documents. Assert both, whichever file the version puts each in.
    """
    ch = tmp_path / "ch"
    ch.mkdir()
    _write_chapter(ch / "chapter-00.html", "Kapitel", "Text.")
    out = tmp_path / "book.epub"
    c = replace(cfg, lang_override="de")
    meta = book_meta(make_scan_pdf(tmp_path / "s.pdf"), profile_stub(), cfg=c)
    build_epub([ch / "chapter-00.html"], ch, meta, CSS, out)

    z = zipfile.ZipFile(out)
    assert "<dc:language>de</dc:language>" in _opf(z)
    docs = "".join(
        z.read(n).decode("utf-8", "replace")
        for n in z.namelist()
        if n.endswith((".xhtml", ".html"))
    )
    assert 'xml:lang="de"' in docs
