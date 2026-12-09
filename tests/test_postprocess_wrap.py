"""Tests for the line-wrap join / hyphenation / CJK-spacing stage of postprocess."""

import pytest
from bs4 import BeautifulSoup
from bs4.element import Comment

from pdf2epub.models import Lang
from pdf2epub.postprocess import PostStats, repair_document


def _visible_text(html: str) -> str:
    """Text of ``html`` with comments dropped, whitespace left alone."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.find_all(string=lambda s: isinstance(s, Comment)):
        node.extract()
    return soup.get_text()


def test_join_wrapped_paragraph(cfg):
    html = '<div><p>The committee concluded that the</p><p>policy required immediate revision.</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert "the policy required" in out
    assert out.count("<p>") == 1 and stats.joins == 1


def test_no_join_after_sentence_end(cfg):
    html = '<div><p>End of chapter.</p><p>A new beginning starts here.</p></div>'
    out, _ = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2


def test_hyphen_repair(cfg):
    html = '<div><p>the main-</p><p>stream discussion continues</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert "mainstream" in out and stats.hyphen_repairs == 1


def test_cjk_whitespace_removal(cfg):
    html = '<div><p>这是 一个中文 句子。</p></div>'
    out, stats = repair_document(html, Lang.ZH, cfg)
    assert "这是一个中文句子。" in out
    assert stats.cjk_spaces == 2  # both ideograph-adjacent spaces were counted


# --- join guard rails -------------------------------------------------------


@pytest.mark.parametrize("tail", ["Ends with a bang!", "Semicolon here;", "Colon here:", "Em dash —"])
def test_no_join_after_other_sentence_punctuation(cfg, tail):
    html = f"<div><p>{tail}</p><p>And the following paragraph runs on.</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


def test_no_join_when_first_paragraph_too_long(cfg):
    first = "a" * 61  # 61 chars: above the 60-character wrap threshold
    html = f"<div><p>{first}</p><p>next paragraph</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


def test_hyphen_join_ignores_length_threshold(cfg):
    first = "the discussion continued across the printed line and ended with a hyphenated syl-"
    assert len(first) > 60
    html = f"<div><p>{first}</p><p>lable word follows here</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert "hyphenated syllable" in out and stats.hyphen_repairs == 1


def test_hyphen_not_repaired_before_capital(cfg):
    html = '<div><p>the Main-</p><p>Stream of thought continues</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.hyphen_repairs == 0
    assert "Main- Stream" in out and out.count("<p>") == 1


def test_zh_join_inserts_no_space(cfg):
    html = "<div><p>这是第一段</p><p>继续的内容</p></div>"
    out, stats = repair_document(html, Lang.ZH, cfg)
    assert "这是第一段继续的内容" in out and stats.joins == 1


def test_mixed_lang_join_uses_space(cfg):
    html = "<div><p>这是第一段</p><p>more prose</p></div>"
    out, stats = repair_document(html, Lang.MIXED, cfg)
    assert "这是第一段 more" in out and stats.joins == 1


def test_ideograph_join_drops_space_for_mixed_document(cfg):
    # Spec §7.4: no space re-insertion between CJK characters, whatever the
    # document language says.
    html = "<div><p>第一段结束</p><p>第二段开始</p></div>"
    out, stats = repair_document(html, Lang.MIXED, cfg)
    assert "第一段结束第二段开始" in out and stats.joins == 1


def test_lang_as_plain_string_still_joins_without_space(cfg):
    # A Lang round-tripped through the database arrives as the raw value "zh".
    html = "<div><p>这是第一段</p><p>继续的内容</p></div>"
    out, stats = repair_document(html, "zh", cfg)  # type: ignore[arg-type]
    assert "这是第一段继续的内容" in out and stats.joins == 1


def test_cascading_join_merges_three_paragraphs(cfg):
    html = "<div><p>one</p><p>two</p><p>three</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 1 and stats.joins == 2
    assert "one two three" in out


def test_non_paragraph_sibling_breaks_chain(cfg):
    html = '<div><p>first line</p><div>block</div><p>second line</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and out.count("<div>") == 2 and stats.joins == 0


def test_heading_sibling_breaks_chain(cfg):
    html = "<div><p>first line</p><h2>Heading</h2><p>second line</p></div>"
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


def test_text_node_between_paragraphs_breaks_chain(cfg):
    html = '<div><p>first line</p>loose text<p>second line</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


def test_paragraph_with_image_is_not_merged(cfg):
    html = '<div><p>ends without punctuation</p><p><img src="a.png" />figure caption</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and out.count("<img") == 1 and stats.joins == 0


def test_paragraph_containing_image_does_not_merge_forward(cfg):
    html = '<div><p><img src="a.png" />ends without punctuation</p><p>next paragraph</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


def test_cjk_strip_removes_nbsp_and_ideographic_space(cfg):
    html = "<div><p>中文\u00a0句子\u3000尾巴</p></div>"
    out, stats = repair_document(html, Lang.ZH, cfg)
    assert "中文句子尾巴" in out and stats.cjk_spaces == 2


def test_cjk_strip_keeps_latin_nbsp(cfg):
    html = "<div><p>latin\u00a0words stay apart</p></div>"
    out, _ = repair_document(html, Lang.EN, cfg)
    assert "latin\u00a0words" in out


def test_trailing_comment_does_not_block_hyphen_repair(cfg):
    html = '<div><p>the main-<!-- page 3 anchor --></p><p>stream of thought</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.hyphen_repairs == 1 and stats.joins == 1
    assert "mainstream of thought" in " ".join(_visible_text(out).split())
    assert "main-" not in out


def test_trailing_whitespace_and_comment_do_not_block_hyphen_repair(cfg):
    html = '<div><p>the main-  <!-- anchor -->\n</p><p>stream of thought</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.hyphen_repairs == 1
    assert "mainstream of thought" in " ".join(_visible_text(out).split())


def test_children_are_preserved_across_join(cfg):
    html = '<div><p>wrapped text with <em>emphasis</em></p><p>and the tail</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 1 and stats.joins == 1
    assert "<em>emphasis</em>" in out
    visible = " ".join(BeautifulSoup(out, "html.parser").get_text().split())
    assert visible.endswith("wrapped text with emphasis and the tail")


def test_joins_across_separate_containers(cfg):
    html = '<div><p>first</p></div><div><p>second</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<p>") == 2 and stats.joins == 0


# --- CJK whitespace ---------------------------------------------------------


def test_cjk_strip_ignores_cjk_punctuation_gap(cfg):
    # U+3002/U+3000 are not ideographs: the space after 。 must survive.
    html = "<div><p>你好。 世界</p></div>"
    out, _ = repair_document(html, Lang.ZH, cfg)
    assert "你好。 世界" in out


def test_cjk_strip_runs_for_non_chinese_document(cfg):
    html = "<div><p>English frame 中文 句子 tail</p></div>"
    out, _ = repair_document(html, Lang.EN, cfg)
    assert "中文 句子" not in out and "English frame 中文句子 tail" in out


def test_cjk_strip_does_not_touch_latin_spaces(cfg):
    html = "<div><p>plain latin words stay apart</p></div>"
    out, _ = repair_document(html, Lang.EN, cfg)
    assert "plain latin words stay apart" in out


# --- contract ---------------------------------------------------------------


def test_returns_fragment_without_html_or_body_wrapper(cfg):
    html = '<div><p>just a paragraph</p></div>'
    out, _ = repair_document(html, Lang.EN, cfg)
    assert "<html" not in out and "<head" not in out and "<div>" in out
    assert "<body" not in out and "</body>" not in out


def test_untouched_document_reports_zero_counters(cfg):
    html = '<div><p>A complete sentence.</p><p>Another one.</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats == PostStats()
    assert out.count("<p>") == 2
