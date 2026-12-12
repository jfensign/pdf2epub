"""PDF page-1 cover extraction (pdf2epub.cover)."""

import io

import fitz  # PyMuPDF, same builder the conftest PDFs use
from PIL import Image

from pdf2epub.cover import extract_page1_cover


def _jpeg(w: int, h: int) -> bytes:
    row = bytes((x * 7) % 256 for x in range(w))
    im = Image.frombytes("RGB", (w, h), row * (h * 3))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _pdf_with_page1_image(tmp_path, w: int, h: int, *, text: str = ""):
    doc = fitz.open()
    page = doc.new_page(width=300, height=400)
    page.insert_image(fitz.Rect(0, 0, 300, 400), stream=_jpeg(w, h))
    if text:
        page.insert_text((20, 50), text)
    pdf = tmp_path / "book.pdf"
    doc.save(pdf)
    doc.close()
    return pdf


def test_extracts_large_page1_image(tmp_path):
    pdf = _pdf_with_page1_image(tmp_path, 525, 697)
    cover = extract_page1_cover(pdf, tmp_path / "out")
    assert cover is not None and cover.is_file()
    with Image.open(cover) as im:
        assert im.size == (525, 697)


def test_tiny_logo_is_not_a_cover(tmp_path):
    pdf = _pdf_with_page1_image(tmp_path, 70, 72)
    assert extract_page1_cover(pdf, tmp_path / "out") is None


def test_text_only_page1_yields_nothing(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=300, height=400)
    page.insert_text((20, 50), "Title page, no art.")
    pdf = tmp_path / "t.pdf"
    doc.save(pdf)
    doc.close()
    assert extract_page1_cover(pdf, tmp_path / "out") is None


def test_missing_pdf_is_not_an_error(tmp_path):
    assert extract_page1_cover(tmp_path / "nope.pdf", tmp_path / "out") is None


def test_corrupt_pdf_is_not_an_error(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 not really")
    assert extract_page1_cover(bad, tmp_path / "out") is None


def test_biggest_image_on_page1_wins(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=300, height=400)
    page.insert_image(fitz.Rect(10, 10, 40, 50), stream=_jpeg(60, 80))  # small logo
    page.insert_image(fitz.Rect(0, 0, 300, 400), stream=_jpeg(480, 640))  # cover art
    pdf = tmp_path / "two.pdf"
    doc.save(pdf)
    doc.close()
    cover = extract_page1_cover(pdf, tmp_path / "out")
    assert cover is not None
    with Image.open(cover) as im:
        assert im.size == (480, 640)
