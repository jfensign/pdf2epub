import hashlib
import json

import pytest

from pdf2epub.package import BookMeta
from pdf2epub.sidecars import MarkdownUnavailable, html_to_markdown, write_sidecars


def test_write_sidecars(tmp_path, profile_stub):
    epub = tmp_path / "book-abcd.epub"
    epub.write_bytes(b"EPUB")
    md = tmp_path / "book.md"
    md.write_text("# Ch\n\ntext\n", encoding="utf-8")
    paths = write_sidecars(
        library=tmp_path, stem="book-abcd",
        meta=BookMeta(title="T", author=None, lang="en"),
        profile=profile_stub(pages=3), gate=None, epub=epub,
        markdown_src=md, llm={"applied": 2, "skipped": 1},
    )
    meta_json = json.loads((tmp_path / "book-abcd.metadata.json").read_text())
    assert meta_json["title"] == "T" and meta_json["pages"] == 3
    assert meta_json["sha256"] == hashlib.sha256(b"EPUB").hexdigest()
    assert meta_json["llm_repair"] == {"applied": 2, "skipped": 1}
    assert meta_json["gate_status"] is None
    assert (tmp_path / "book-abcd.md").read_text() == "# Ch\n\ntext\n"
    assert len(paths) == 2


def test_write_sidecars_no_md(tmp_path, profile_stub):
    epub = tmp_path / "book.epub"
    epub.write_bytes(b"x")
    paths = write_sidecars(
        library=tmp_path, stem="book", meta=BookMeta(title="T", author="A", lang="en"),
        profile=profile_stub(), gate=None, epub=epub, markdown_src=None, llm=None,
    )
    assert [p.name for p in paths] == ["book.metadata.json"]
    payload = json.loads(paths[0].read_text())
    assert payload["llm_repair"] is None and payload["author"] == "A"


def test_html_to_markdown_skips_when_pandoc_missing(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("pandoc")
    monkeypatch.setattr("pdf2epub.sidecars.subprocess.run", boom)
    with pytest.raises(MarkdownUnavailable):
        html_to_markdown(tmp_path / "a.html", tmp_path / "a.md")
