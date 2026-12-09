"""Tests for Task 6: heading normalization, language metadata, chapter split."""

from dataclasses import replace

import pytest

from pdf2epub.models import Lang
from pdf2epub.postprocess import repair_document, split_chapters

# --- the four tests from the task brief ------------------------------------


def test_extra_h1_demoted(cfg):
    html = "<div><h1>Title</h1><p>a</p><h1>Another</h1><p>b</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<h1>") == 1 and stats.headings_mapped == 1


def test_lang_set(cfg):
    out, _ = repair_document("<div><p>x</p></div>", Lang.ZH, cfg)
    assert 'lang="zh"' in out


def test_small_doc_single_chapter(cfg, tmp_path):
    paths = split_chapters("<div><h2>A</h2><p>x</p></div>", tmp_path, cfg)
    assert len(paths) == 1


def test_big_doc_splits_on_h2(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)  # tiny: force split
    body = "".join(f"<h2>Ch {i}</h2><p>{'lorem ' * 500}</p>" for i in range(4))
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    assert len(paths) >= 4 and paths[0].name == "chapter-00.html"
    assert all("Ch" in p.read_text() for p in paths[1:])


# --- heading normalization details -----------------------------------------


def test_first_h1_in_document_order_is_kept(cfg):
    html = "<div><h2>Sub</h2><p>a</p><h1>Real title</h1><p>b</p><h1>More</h1></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<h1>") == 1
    assert out.index("Real title") < out.index("More")
    assert stats.headings_mapped == 1  # only the demotion is a mapping


def test_existing_h2_is_untouched_by_demotion(cfg):
    html = "<div><h2>Sub</h2><h1>Title</h1><h1>Extra</h1></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert "<h2>Sub</h2>" in out
    assert out.count("<h2>") == 2 and stats.headings_mapped == 1


def test_nested_extra_h1_demoted_and_attributes_kept(cfg):
    html = '<div><h1>T</h1><section><h1 class="x">S</h1></section></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<h1>") == 1 and stats.headings_mapped == 1
    assert '<h2 class="x">S</h2>' in out


def test_single_h1_is_not_demoted(cfg):
    html = "<div><h1>Only</h1><p>a</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert "<h1>Only</h1>" in out and stats.headings_mapped == 0


# --- language metadata -----------------------------------------------------


@pytest.mark.parametrize(
    ("lang", "expected"),
    [(Lang.ZH, "zh"), (Lang.MIXED, "zh"), (Lang.EN, "en"), (Lang.OTHER, "en")],
)
def test_lang_metadata_follows_document_language(cfg, lang, expected):
    out, _ = repair_document("<div><p>x</p></div>", lang, cfg)
    assert f'lang="{expected}"' in out


def test_lang_survives_a_second_repair_without_duplicate_notes(cfg):
    first, _ = repair_document("<div><p>x</p></div>", Lang.ZH, cfg)
    second, _ = repair_document(first, Lang.ZH, cfg)
    assert second.count("pdf2epub:html") == 1


# --- standalone chapter files ----------------------------------------------


def test_chapter_file_is_standalone_xhtml(cfg, tmp_path):
    out, _ = repair_document("<div><p>body copy</p></div>", Lang.ZH, cfg)
    paths = split_chapters(out, tmp_path, cfg)
    text = paths[0].read_text()
    assert text.startswith("<!DOCTYPE html>")
    assert '<html lang="zh" xml:lang="zh">' in text
    assert '<meta charset="utf-8"/>' in text  # EPUBCheck requires it
    assert "<title>pdf2epub</title>" in text
    assert "<p>body copy</p>" in text
    assert "pdf2epub:html" not in text  # the note is consumed, not shipped


def test_chapter_defaults_to_english_without_lang_metadata(cfg, tmp_path):
    paths = split_chapters("<div><p>x</p></div>", tmp_path, cfg)
    assert '<html lang="en" xml:lang="en">' in paths[0].read_text()


def test_single_chapter_body_is_verbatim(cfg, tmp_path):
    html = '<div><p class="lead">Keep <em>me</em> as-is</p><img src="a.png" /></div>'
    paths = split_chapters(html, tmp_path, cfg)
    text = paths[0].read_text()
    assert '<p class="lead">Keep <em>me</em> as-is</p>' in text


def test_split_creates_output_directory(cfg, tmp_path):
    paths = split_chapters("<div><p>x</p></div>", tmp_path / "chapters", cfg)
    assert paths[0].parent == tmp_path / "chapters" and paths[0].exists()


# --- splitting -------------------------------------------------------------


def test_content_before_first_h2_stays_in_chapter_00(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = "<p>Front matter</p>" + "".join(
        f"<h2>Ch {i}</h2><p>{'lorem ' * 300}</p>" for i in range(2)
    )
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    # chapter-00 is the front matter on its own; every <h2> section gets its own
    # file, so Ch 0 opens chapter-01 rather than sharing the front-matter file.
    assert [path.name for path in paths] == [
        "chapter-00.html",
        "chapter-01.html",
        "chapter-02.html",
    ]
    first = paths[0].read_text()
    assert "Front matter" in first and "Ch 0" not in first
    assert "Ch 0" in paths[1].read_text() and "Ch 1" in paths[2].read_text()


def test_no_empty_chapter_when_document_starts_with_h2(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = "".join(f"<h2>Ch {i}</h2><p>{'lorem ' * 300}</p>" for i in range(2))
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    assert [path.name for path in paths] == ["chapter-00.html", "chapter-01.html"]
    assert "Ch 0" in paths[0].read_text() and "Ch 1" in paths[1].read_text()


def test_oversized_section_falls_back_to_h3(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = "<h2>Big</h2>" + "".join(
        f"<h3>S{i}</h3><p>{'lorem ' * 200}</p>" for i in range(3)
    )
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    assert len(paths) == 4
    assert "Big" in paths[0].read_text()
    for index, path in enumerate(paths[1:]):
        assert f"S{index}" in path.read_text()


def test_section_without_h3_is_written_whole(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    big = f"<div><h2>A</h2><p>{'lorem ' * 500}</p></div>"
    paths = split_chapters(big, tmp_path, cfg2)
    assert len(paths) == 1  # one oversized section, no h3 to split on
    assert len(paths[0].read_text().encode("utf-8")) > 1024


def test_gate_counts_utf8_bytes_not_characters(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = f"<h2>A</h2><p>{'字' * 330}</p><h2>B</h2><p>{'字' * 330}</p>"
    assert len(body) < 1024  # a character count would stay a single chapter
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    assert len(paths) == 2


def test_splitting_preserves_every_paragraph_once(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    filler = "word " * 400
    # Docling shape: one <div> per page, each chapter opening inside its page.
    pages = "".join(
        f'<div data-page="{i}"><h2>Ch {i}</h2><p>body {i} {filler}</p>'
        f"<p>tail {i}.</p></div>"
        for i in range(3)
    )
    paths = split_chapters(f"<h1>Book</h1>{pages}", tmp_path, cfg2)
    joined = "".join(path.read_text() for path in paths)
    assert "<h1>Book</h1>" in joined
    for index in range(3):
        assert joined.count(f"Ch {index}") == 1
        assert joined.count(f"tail {index}.") == 1
    assert joined.count("word ") == 1200  # nothing dropped mid-chapter


def test_cut_inside_a_page_container_keeps_its_attributes(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    page = (
        '<div class="page" data-page="7">'
        + "".join(f"<h2>S{i}</h2><p>{'lorem ' * 300}</p>" for i in range(2))
        + "</div>"
    )
    paths = split_chapters(page, tmp_path, cfg2)
    assert len(paths) == 2
    for path in paths:
        text = path.read_text()
        assert 'data-page="7"' in text and 'class="page"' in text


def test_cut_inside_a_nested_container_keeps_the_nesting(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = "".join(f"<h2>S{i}</h2><p>{'lorem ' * 300}</p>" for i in range(2))
    paths = split_chapters(
        f"<div class='outer'><div class='inner'>{body}</div></div>", tmp_path, cfg2
    )
    assert len(paths) == 2
    for path in paths:
        text = path.read_text()
        assert "outer" in text and "inner" in text


def test_no_chapter_is_only_whitespace(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    sections = "".join(f"<h2>S{i}</h2><p>{'lorem ' * 300}</p>" for i in range(3))
    paths = split_chapters(f"\n  \n{sections}", tmp_path, cfg2)
    assert len(paths) == 3
    for path in paths:
        assert path.read_text().split("<body>")[1].strip()


def test_chapters_are_written_in_order(cfg, tmp_path):
    cfg2 = replace(cfg, chapter_split_kb=1)
    body = "".join(f"<h2>Ch {i}</h2><p>{'lorem ' * 300}</p>" for i in range(5))
    paths = split_chapters(f"<div>{body}</div>", tmp_path, cfg2)
    assert [path.name for path in paths] == [
        f"chapter-{index:02d}.html" for index in range(5)
    ]
    for index, path in enumerate(paths):
        assert f"Ch {index}" in path.read_text()
