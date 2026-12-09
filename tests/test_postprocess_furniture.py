"""Tests for the running header/footer/page-number stage of postprocess."""

from pdf2epub.models import Lang
from pdf2epub.postprocess import repair_document

PAGE = '<div data-page="{n}"><p>{header}</p><p>Body sentence number {n} with plenty of unique content here.</p><p>{n}</p></div>'


def furniture_html(header="Company Confidential 2024", pages=8):
    return "<div>" + "".join(PAGE.format(n=i, header=header) for i in range(1, pages + 1)) + "</div>"


def test_repeated_header_and_pagenum_removed(cfg):
    out, stats = repair_document(furniture_html(), Lang.EN, cfg)
    assert "Company Confidential" not in out
    assert stats.furniture_removed == 16          # 8 headers + 8 page numbers
    assert "unique content" in out


def test_unique_top_line_kept(cfg):
    # header text appears on only 2 of 8 pages -> not furniture
    pages = [PAGE.format(n=i, header="Chapter notes" if i <= 2 else f"Intro {i}") for i in range(1, 9)]
    out, _ = repair_document("<div>" + "".join(pages) + "</div>", Lang.EN, cfg)
    assert "Chapter notes" in out


# --- fixtures for hand-built pages ------------------------------------------

WORDS = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel")

# Body text must stay unique across pages after digits are normalised to '#',
# hence the distinct words rather than the page number.
BODY = "<p>Body paragraph {word} with enough unique words to stay on its own page.</p>"


def pages_html(blocks_per_page: list[list[str]]) -> str:
    """Wrap each list of blocks in one ``<div data-page="N">`` element."""
    pages = [
        f'<div data-page="{n}">' + "".join(blocks) + "</div>"
        for n, blocks in enumerate(blocks_per_page, start=1)
    ]
    return "<div>" + "".join(pages) + "</div>"


def body(index: int) -> str:
    return BODY.format(word=WORDS[(index - 1) % len(WORDS)])


# --- page numbers -----------------------------------------------------------


def test_varied_page_numbers_removed_even_when_unique(cfg):
    # Running roman numerals are all different, so no single text repeats;
    # the bare-page-number rule is what removes them.
    numerals = ["i", "ii", "iii", "iv", "v"]
    html = pages_html(
        [[f"<p>Preamble {WORDS[i - 1]}</p>", body(i), f"<p>{numeral}</p>"]
         for i, numeral in enumerate(numerals, start=1)]
    )
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 5
    assert "Preamble alpha" in out and "unique words" in out


def test_page_number_like_text_on_two_pages_kept(cfg):
    # Below the three-page floor for the bare-page-number rule.
    html = pages_html(
        [[f"<p>Preamble {WORDS[i - 1]}</p>", body(i), f"<p>{i}</p>"] for i in (1, 2)]
    )
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "<p>1</p>" in out and "<p>2</p>" in out


# --- repeated-text rule -----------------------------------------------------


def test_repeated_footer_removed(cfg):
    html = pages_html([[body(i), f"<p>Page {i} of 300 — Acme Reports</p>"] for i in range(1, 6)])
    out, stats = repair_document(html, Lang.EN, cfg)
    # 'Page # of ### — Acme Reports' is one identity on 5 of 5 pages.
    assert stats.furniture_removed == 5
    assert "Acme Reports" not in out
    assert "Body paragraph golf" not in out  # pages 1..5 use alpha..echo only


def test_long_repeated_footer_kept(cfg):
    footer = "Acme Reports quarterly disclosure " * 4  # > 80 chars, repeats on every page
    assert len(footer) > 80
    html = pages_html([[body(i), f"<p>{footer}</p>"] for i in range(1, 6)])
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "Acme Reports" in out


def test_minority_repeated_header_kept(cfg):
    # Repeats on 3 of 8 pages: below the 60 % threshold.
    pages = [
        [f"<p>{'Repeated banner' if i <= 3 else f'Unique heading {WORDS[i - 1]}'}</p>", body(i)]
        for i in range(1, 9)
    ]
    out, stats = repair_document(pages_html(pages), Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "Repeated banner" in out


def test_two_page_document_keeps_everything(cfg):
    html = furniture_html(pages=2)
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "Company Confidential" in out


# --- candidate selection ----------------------------------------------------


def test_candidate_may_be_a_container_and_is_not_descended(cfg):
    # The repeated furniture lives in the first child container; the stage uses
    # the container as-is instead of reaching inside it.
    html = pages_html(
        [
            [
                f'<div class="hdr"><span>Annual Report {WORDS[i - 1]}</span></div>',
                body(i),
                f'<div class="mid"><p>Mid {WORDS[i - 1]}</p><p>Trailing {i}</p></div>',
            ]
            for i in range(1, 6)
        ]
    )
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0  # every header container is unique
    assert "Annual Report alpha" in out
    assert "Trailing 3" in out


def test_repeated_container_candidate_removed(cfg):
    html = pages_html(
        [
            [
                '<div class="hdr"><span>Annual Report</span></div>',
                body(i),
                f'<div class="mid"><p>Mid {WORDS[i - 1]}</p><p>Trailing {i}</p></div>',
            ]
            for i in range(1, 6)
        ]
    )
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 5  # the five header containers only
    assert "Annual Report" not in out
    assert "Mid alpha" in out


def test_candidate_containing_image_is_kept(cfg):
    html = pages_html(
        [['<p><img src="logo.png" />Confidential</p>', body(i), f"<p>{i}</p>"]
         for i in range(1, 6)]
    )
    out, stats = repair_document(html, Lang.EN, cfg)
    assert out.count("<img") == 5
    assert stats.furniture_removed == 5  # the five bare page numbers only
    assert "Confidential" in out


def test_single_block_page_is_not_furniture(cfg):
    # A page with one block has no top/bottom zone to compare: its only block
    # is content, however well it repeats across pages.
    html = pages_html([[f"<p>{header}</p>"] for header in
                       ["Same line every time", "Same line every time", "Same line every time",
                        "Same line every time", "Same line every time", "Same line every time"]])
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "Same line every time" in out


def test_no_page_markers_means_no_furniture_stage(cfg):
    html = '<div><p>Company Confidential 2024</p><p>Body text here.</p></div>'
    out, stats = repair_document(html, Lang.EN, cfg)
    assert stats.furniture_removed == 0
    assert "Company Confidential" in out


def test_furniture_is_stripped_before_the_join_stage(cfg):
    # Removal first leaves one body paragraph per page, so the join stage has
    # nothing to merge. Joining first would have swallowed each header into the
    # following paragraph and destroyed its candidacy.
    out, stats = repair_document(furniture_html(), Lang.EN, cfg)
    assert out.count("<p>") == 8 and stats.joins == 0
    assert "Company Confidential" not in out
