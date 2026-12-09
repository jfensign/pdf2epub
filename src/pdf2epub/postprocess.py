"""HTML post-processing: repair PDF extraction artifacts (spec §7.4).

BeautifulSoup-based pipeline. Task 4 implements the first stage — line-wrap
join, intra-word hyphenation, and CJK whitespace — and Task 5 the second,
running furniture removal. Later tasks append stages (heading mapping, chapter
splitting, images) inside :func:`repair_document`.

:func:`split_chapters` is the packaging half of the stage: it turns the
repaired fragment into the standalone chapter files that become the EPUB spine.
It is called by the pipeline (Task 13), not from :func:`repair_document`.
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bs4 import (
    BeautifulSoup,
    Doctype,
    FeatureNotFound,
    NavigableString,
    PageElement,
    Tag,
)
from bs4.element import Comment, ProcessingInstruction

from pdf2epub.config import Config
from pdf2epub.models import Lang

# A paragraph whose visible text ends with one of these is treated as a
# complete sentence/heading and never merged with its successor.
SENTENCE_FINAL = ".!?;:—\"'»”’"

# Maximum visible length of a paragraph that still looks like a wrapped line.
# Deliberate exemption: the hyphen rule in _merge() is NOT gated by this
# threshold — soft-hyphenated PDF lines routinely exceed 60 visible characters,
# and only a real wrap leaves a trailing "-" followed by a lowercase fragment.
WRAP_MAX_CHARS = 60

_BLOCKISH = {"img", "h1", "h2", "h3", "h4", "h5", "h6"}

# --- running furniture (spec §7.4) ------------------------------------------

# A repeated candidate is furniture when its normalised text is a candidate on
# at least this share of the pages that have candidates at all.
FURNITURE_RATIO = 0.6

# Neither rule fires below this many candidate-bearing pages: short documents
# cannot tell a running header from a genuine refrain.
FURNITURE_MIN_PAGES = 3

# Ceiling for the repeated-text rule, measured on the whitespace-collapsed
# visible text so a footer split over two PDF lines is not disqualified by the
# newline it carries. The page-number rule needs no ceiling: its pattern is
# short by construction.
FURNITURE_MAX_CHARS = 80

# Bare page numbers: digits, roman numerals, and the punctuation that frames
# them (``- 12 -``, ``iii``, ``12 / 340``). Letters outside ``IVXLCDM``, such as
# the "p" of ``p. 4``, deliberately do not match.
_PAGE_NUMBER = re.compile(r"^\s*[\dIVXLCDMivxlcdm\s\-–—/.]+\s*$")

# ``2024`` and ``2025`` are the same running header, so digits normalise away
# before candidates are compared.
_DIGIT = re.compile(r"\d")

# Comment/Doctype/PI subclasses are yielded by ``find_all(string=True)`` but are
# not visible text, so the node walks below skip them.
_MARKUP = (Comment, Doctype, ProcessingInstruction)

_CJK_SPACE_RUN = re.compile(r"\s+")

# --- headings, language metadata, chapter split (spec §7.4) ----------------

# Language code for ``<html lang>``/``xml:lang``: the classifier's ZH and MIXED
# both need Chinese typesetting behaviour in the reader, everything else is
# treated as English.
_LANG_CODES: dict[Lang, str] = {Lang.ZH: "zh", Lang.MIXED: "zh"}

# :func:`repair_document` returns body contents with no ``<html>`` element, so
# the language cannot travel on the document tag. It travels as this marker
# element instead — a ``<meta>`` carrying the language in its ``lang``
# attribute — which :func:`split_chapters` consumes and removes before writing
# the standalone chapter files. A comment was the obvious choice and does not
# work: BeautifulSoup renders a comment child without its ``<!-- -->`` delimiters
# when the fragment is serialized node by node, so it would turn into visible
# text in the book.
_LANG_META = "pdf2epub:html"

# Standalone XHTML shell for one chapter. The ``charset`` meta is required by
# EPUBCheck, and ``title`` is a mandatory EPUB spine item.
_STANDALONE_TEMPLATE = (
    "<!DOCTYPE html>\n"
    '<html lang="{lang}" xml:lang="{lang}">\n'
    "<head>\n"
    '<meta charset="utf-8"/>\n'
    "<title>pdf2epub</title>\n"
    "</head>\n"
    "<body>\n"
    "{body}\n"
    "</body>\n"
    "</html>\n"
)

# Split points in order of preference: chapters break before ``<h2>``, and a
# section still over the limit is broken again before its ``<h3>`` headings.
_SPLIT_LEVELS = ("h2", "h3")

_Node = PageElement  # bs4's base class for Tag, NavigableString, and friends


@dataclass
class PostStats:
    """Counters for one :func:`repair_document` run."""

    joins: int = 0
    hyphen_repairs: int = 0
    furniture_removed: int = 0
    headings_mapped: int = 0
    chapters_split: int = 0
    images: int = 0
    cjk_spaces: int = 0


@dataclass
class _Candidate:
    """One first/last page block under consideration as furniture."""

    element: Tag
    key: str  # normalised identity: whitespace collapsed, digits -> ``#``
    text: str  # whitespace-collapsed visible text, for the length ceiling
    is_page_number: bool  # matches ``_PAGE_NUMBER`` on the un-normalised text


def repair_document(html: str, lang: Lang, cfg: Config) -> tuple[str, PostStats]:
    """Repair an HTML fragment, returning the fragment and stage counters.

    The result is the contents of the parser's ``<body>`` with no
    ``<html>``/``<head>``/``<body>`` wrapper — the wrapper is added by the
    packaging stage (Task 6). When the parser synthesised no ``<body>``, the
    input fragment is returned unchanged.
    """
    soup = _parse(html)
    stats = PostStats()
    # Furniture removal runs first on purpose: the join stage merges a short
    # repeated header into the body paragraph that follows it, which destroys
    # the page-candidate signal this stage depends on.
    # Pinned order: furniture first (the join stage would merge a repeated
    # header into the paragraph below it and destroy the page-candidate
    # signal), then wrapping, then headings. Hyphen repair and CJK whitespace
    # run inside _join_wrapped_lines, in that relative order.
    _strip_repeated_furniture(soup, stats)
    _join_wrapped_lines(soup, lang, stats)
    _normalize_headings(soup, lang, stats)
    # Extension points for later stages:
    #   stats.images = _externalize_data_uris(soup, ...)           # Task 7
    body = soup.body
    fragment = "".join(str(child) for child in body.contents) if body else str(soup)
    return fragment, stats


def split_chapters(html: str, out_dir: Path, cfg: Config) -> list[Path]:
    """Write ``html`` as standalone chapter files and return their paths.

    A document up to ``cfg.chapter_split_kb`` KiB — measured on the serialized
    body, UTF-8 — is written whole as ``chapter-00.html``. A larger document
    breaks before every ``<h2>``, and any section still over the limit breaks
    again before its ``<h3>`` headings; a section with no ``<h3>`` inside it is
    written whole, since nothing finer exists. Headings nested inside Docling's
    per-page ``<div>``s cut too: the page element is duplicated around the cut so
    nesting survives. Content before the first heading is front matter and stays
    in ``chapter-00.html``; when there is none, the first ``<h2>`` section takes
    that slot rather than shipping an empty chapter.

    ``html`` is the fragment from :func:`repair_document` (or any fragment or
    full document): each file is a complete XHTML document so EPUBCheck accepts
    it as a spine item, and the language recorded by :func:`repair_document` is
    preserved, defaulting to English.
    """
    soup = _parse(html)
    lang = _consume_lang_meta(soup) or _html_lang(soup)
    body = soup.body
    nodes = list(body.contents) if body is not None else list(soup.contents)
    fragment = _serialize(nodes)
    out_dir.mkdir(parents=True, exist_ok=True)
    limit = max(cfg.chapter_split_kb, 1) * 1024
    if len(fragment.encode("utf-8")) <= limit:
        return [_write_chapter(out_dir, 0, fragment, lang)]
    sections = _split_sections(nodes, _SPLIT_LEVELS, limit)
    return [
        _write_chapter(out_dir, index, _serialize(section), lang)
        for index, section in enumerate(sections)
    ]


def _normalize_headings(soup: BeautifulSoup, lang: Lang, stats: PostStats) -> None:
    """Stage 3: a single ``<h1>`` per document, plus language metadata.

    The first ``<h1>`` in document order is the book title; every later ``<h1>``
    is demoted to ``<h2>`` so the EPUB outline has one root, counted in
    ``stats.headings_mapped``. Headings from ``<h2>`` down are never retagged.
    ``lang`` is written onto ``<html lang=... xml:lang=...>`` and, because the
    returned fragment carries no ``<html>`` element, mirrored as the
    ``pdf2epub:html`` marker element at the top of the body for the packaging
    stage.
    """
    code = _LANG_CODES.get(lang, "en")  # lang arrives as Lang or its raw value
    if soup.html is not None:
        soup.html["lang"] = code
        soup.html["xml:lang"] = code
    _set_lang_meta(soup, code)
    kept: Tag | None = None
    for heading in soup.find_all("h1"):
        if kept is None:
            kept = heading
            continue
        heading.name = "h2"
        stats.headings_mapped += 1


def _set_lang_meta(soup: BeautifulSoup, code: str) -> None:
    """(Re)write the ``pdf2epub:html`` language marker as the first body node."""
    _consume_lang_meta(soup)
    target: Tag = soup.body if soup.body is not None else soup
    meta = soup.new_tag("meta")
    meta["name"] = _LANG_META
    meta["lang"] = code
    target.insert(0, meta)


def _consume_lang_meta(soup: BeautifulSoup) -> str | None:
    """Return the language of any ``pdf2epub:html`` marker and drop the markers."""
    code: str | None = None
    for meta in soup.find_all("meta"):
        if meta.get("name") != _LANG_META:
            continue
        raw = meta.get("lang")
        if code is None and isinstance(raw, str) and raw:
            code = raw
        meta.decompose()
    return code


def _html_lang(soup: BeautifulSoup) -> str:
    """Language already on ``<html>``, defaulting to English."""
    raw = soup.html.get("lang") if soup.html is not None else None
    value = raw[0] if isinstance(raw, list) and raw else raw
    return value if isinstance(value, str) and value else "en"


def _split_sections(
    nodes: Sequence[_Node], levels: tuple[str, ...], limit: int
) -> list[list[_Node]]:
    """Group ``nodes`` into chapters that break before ``levels[0]`` headings.

    Groups with no content — front matter that is nothing but the whitespace
    between tags — are dropped, so a document starting with ``<h2>`` numbers
    its first section ``chapter-00``. A group over ``limit`` is split again on
    the next level, and kept whole when that level finds no split point.
    """
    groups = [group for group in _split_before(nodes, levels[0]) if _has_content(group)]
    if not levels[1:]:
        return groups
    parts: list[list[_Node]] = []
    for group in groups:
        if len(_serialize(group).encode("utf-8")) <= limit:
            parts.append(group)
            continue
        finer = _split_sections(group, levels[1:], limit)
        parts.extend(finer if len(finer) > 1 else [group])
    return parts


def _split_before(nodes: Sequence[_Node], tag: str) -> list[list[_Node]]:
    """Start a new group at every ``tag``, keeping reading order.

    Docling nests each section inside its page ``<div>``, so a heading that is
    not a top-level sibling still has to cut: a container holding ``tag``
    headings is split in place by :func:`_split_container`.
    """
    groups: list[list[_Node]] = [[]]
    for node in nodes:
        if isinstance(node, Tag):
            if node.name == tag:
                groups.append([node])
                continue
            if node.find(tag) is not None:
                # Read the nesting before _split_container moves children.
                begins = _begins_with_section(node, tag)
                inner = _split_container(node, tag)
                if begins:
                    groups.append([inner[0]])  # the container itself is a chapter
                else:
                    groups[-1].append(inner[0])
                groups.extend([part] for part in inner[1:])
                continue
        groups[-1].append(node)
    return groups


def _begins_with_section(container: Tag, tag: str) -> bool:
    """True when ``container``'s first content is a ``tag``, at any depth.

    Such a container holds a section from its first line — a Docling page
    ``<div>`` whose only content is one ``<h2>`` chapter — so it starts a new
    chapter rather than joining the group in progress.
    """
    for child in container.contents:
        if isinstance(child, Tag):
            if child.name == tag:
                return True
            return _begins_with_section(child, tag) if child.find(tag) else False
        if str(child).strip():
            return False  # leading text belongs to the previous section
    return False


def _split_container(container: Tag, tag: str) -> list[_Node]:
    """Distribute ``container``'s children over the split points inside it.

    Returns one node per group: the leading part stays inside ``container``
    itself, and every later part moves into a fresh copy of it, so nesting and
    attributes survive the cut. Returns the container alone when it holds no
    split point.
    """
    parts = [part for part in _split_before(list(container.contents), tag) if part]
    if len(parts) < 2:
        return [container]
    container.clear()
    for node in parts[0]:
        container.append(node)
    out: list[_Node] = [container]
    for part in parts[1:]:
        clone = copy.copy(container)
        clone.clear()  # copy.copy duplicates the children; the clone starts empty
        for node in part:
            node.extract()
            clone.append(node)
        out.append(clone)
    return out


def _has_content(nodes: Sequence[_Node]) -> bool:
    """True when the group holds an element or non-whitespace text."""
    return any(isinstance(node, Tag) or str(node).strip() for node in nodes)


def _serialize(nodes: Sequence[_Node]) -> str:
    """Serialize ``nodes`` in document order, no wrapper."""
    return "".join(str(node) for node in nodes)


def _write_chapter(out_dir: Path, index: int, body: str, lang: str) -> Path:
    """Write one standalone chapter file and return its path."""
    path = out_dir / f"chapter-{index:02d}.html"
    path.write_text(_STANDALONE_TEMPLATE.format(lang=lang, body=body), encoding="utf-8")
    return path


def _strip_repeated_furniture(soup: BeautifulSoup, stats: PostStats) -> None:
    """Stage 2: drop running headers, footers, and page numbers.

    A *candidate* is the first or last block child of an element carrying
    Docling's ``data-page`` marker (see :func:`_page_candidates`). A candidate
    is removed when its normalised text — whitespace collapsed, every digit
    replaced by ``#`` — is also a candidate on :data:`FURNITURE_RATIO` of the
    candidate-bearing pages and it is short enough, or when it is a bare page
    number seen on at least :data:`FURNITURE_MIN_PAGES` pages. Candidates
    holding an ``<img>`` are never removed: a repeated logo or rule image is
    content that the reader still needs, not furniture.
    """
    pages = [
        candidates
        for candidates in (_page_candidates(page) for page in _page_elements(soup))
        if candidates
    ]
    if len(pages) < FURNITURE_MIN_PAGES:
        return
    # Identity is counted once per page: a document that repeats a header twice
    # on the same page still has one header-bearing page.
    key_pages: Counter[str] = Counter()
    number_pages = 0
    for candidates in pages:
        key_pages.update({candidate.key for candidate in candidates})
        if any(candidate.is_page_number for candidate in candidates):
            number_pages += 1
    total = len(pages)
    for candidates in pages:
        for candidate in candidates:
            if _is_furniture(candidate, total, key_pages, number_pages):
                candidate.element.decompose()
                stats.furniture_removed += 1


def _page_elements(soup: BeautifulSoup) -> list[Tag]:
    """Every element carrying a ``data-page`` attribute, in document order."""
    return soup.find_all(attrs={"data-page": True})


def _page_candidates(page: Tag) -> list[_Candidate]:
    """Return the first and last block children of ``page`` as candidates.

    Children are taken as-is — a container child is a candidate in full, the
    stage never descends into it. A page with a single block child yields no
    candidates: that block is the page's content, and removing it would delete
    the page.
    """
    blocks = [child for child in page.contents if isinstance(child, Tag)]
    if len(blocks) < 2:
        return []
    candidates = []
    for block in (blocks[0], blocks[-1]):
        text = " ".join(block.get_text().split())
        key = _DIGIT.sub("#", text)
        if not key:
            continue  # markup-only block (comment, empty tag): nothing to match
        candidates.append(_Candidate(block, key, text, bool(_PAGE_NUMBER.match(text))))
    return candidates


def _is_furniture(
    candidate: _Candidate, total: int, key_pages: Counter[str], number_pages: int
) -> bool:
    """Decide one candidate against the repeated-text and page-number rules."""
    if candidate.element.find("img") is not None:
        return False
    repeated = key_pages[candidate.key] * 10 >= total * 6
    if repeated and len(candidate.text) <= FURNITURE_MAX_CHARS:
        return True
    return candidate.is_page_number and number_pages >= FURNITURE_MIN_PAGES


def _parse(html: str) -> BeautifulSoup:
    """Parse with ``lxml``, falling back to the stdlib parser."""
    try:
        return BeautifulSoup(html, "lxml")
    except FeatureNotFound:  # lxml missing (e.g. slim install) -> stdlib parser
        return BeautifulSoup(html, "html.parser")


def _join_wrapped_lines(
    soup: BeautifulSoup, lang: Lang, stats: PostStats | None = None
) -> PostStats:
    """Stage 1: merge paragraphs split by PDF line wraps and fix CJK spacing.

    CJK whitespace is stripped regardless of ``lang`` (it only ever removes
    spaces sitting between two ideographs); ``lang`` picks the join separator.
    ``stats`` lets callers accumulate counters across stages; a fresh one is
    created when it is omitted.
    """
    stats = stats if stats is not None else PostStats()
    for paragraph in soup.find_all("p"):
        stats.cjk_spaces += _strip_cjk_spaces(paragraph)
    for parent in [soup, *soup.find_all(True)]:
        _join_children(parent, lang, stats)
    return stats


def _visible(element: Tag) -> str:
    """Whitespace-normalised visible text of ``element``."""
    return " ".join(element.get_text().split())


def _join_children(parent: Tag, lang: Lang, stats: PostStats) -> None:
    """Merge adjacent ``<p>`` siblings inside ``parent`` in reading order."""
    node = _first_child(parent)
    while node is not None:
        paragraph = _as_paragraph(node)
        candidate = _next_element(node) if paragraph is not None else None
        if paragraph is not None and candidate is not None and _merge(
            paragraph, candidate, lang, stats
        ):
            # Stay on the merged paragraph: it may wrap again.
            continue
        node = _next_sibling(node)


def _first_child(parent: Tag) -> Tag | NavigableString | None:
    contents = getattr(parent, "contents", None) or []
    return contents[0] if contents else None


def _as_paragraph(node: Tag | NavigableString) -> Tag | None:
    return node if isinstance(node, Tag) and node.name == "p" else None


def _next_sibling(node: Tag | NavigableString) -> Tag | NavigableString | None:
    sibling = node.next_sibling
    return sibling if isinstance(sibling, (Tag, NavigableString)) else None


def _next_element(node: Tag | NavigableString) -> Tag | None:
    """Next sibling element, ignoring whitespace-only text.

    A non-whitespace text node or any non-``<p>`` element breaks the chain.
    """
    sibling = _next_sibling(node)
    while sibling is not None:
        if isinstance(sibling, Tag):
            return sibling
        if str(sibling).strip():
            return None
        sibling = _next_sibling(sibling)
    return None


def _merge(first: Tag, second: Tag, lang: Lang, stats: PostStats) -> bool:
    """Merge ``second`` into ``first`` when the wrap heuristics fire."""
    if second.name != "p":
        return False
    if _blockish(first) or _blockish(second):
        return False
    a, b = _visible(first), _visible(second)
    if not a or not b:
        return False
    if a.endswith("-") and b[:1].islower():
        _strip_trailing(first, "-")
        _append_contents(first, second, separator="")
        stats.joins += 1
        stats.hyphen_repairs += 1
        return True
    if a[-1] in SENTENCE_FINAL or len(a) > WRAP_MAX_CHARS:
        return False
    separator = "" if lang == Lang.ZH or (_is_cjk(a[-1]) and _is_cjk(b[0])) else " "
    _append_contents(first, second, separator=separator)
    stats.joins += 1
    return True


def _blockish(paragraph: Tag) -> bool:
    """True when ``paragraph`` contains an image or heading child."""
    return paragraph.find(list(_BLOCKISH)) is not None


def _append_contents(target: Tag, source: Tag, separator: str) -> None:
    if separator:
        target.append(separator)
    for child in list(source.contents):
        target.append(child)
    source.decompose()


def _text_nodes(element: Tag) -> list[NavigableString]:
    """Visible text nodes of ``element`` in document order, markup excluded."""
    return [
        node
        for node in element.find_all(string=True)
        if isinstance(node, NavigableString) and not isinstance(node, _MARKUP)
    ]


def _strip_trailing(element: Tag, char: str) -> None:
    """Drop trailing ``char`` (and surrounding whitespace) from ``element``."""
    for node in reversed(_text_nodes(element)):
        text = str(node)
        stripped = text.rstrip()
        if not stripped:
            node.extract()
            continue
        if stripped.endswith(char):
            node.replace_with(NavigableString(stripped[:-1]))
        return


def _is_cjk(char: str) -> bool:
    """Ideograph only: U+3000-U+303F punctuation is deliberately excluded."""
    return "\u4e00" <= char <= "\u9fff"


def _strip_cjk_spaces(paragraph: Tag) -> int:
    """Delete whitespace runs sitting between two ideographs inside ``p``."""
    nodes = _text_nodes(paragraph)
    if not nodes:
        return 0
    texts = [str(node) for node in nodes]
    full = "".join(texts)
    drops: set[int] = set()
    for match in _CJK_SPACE_RUN.finditer(full):
        start, end = match.span()
        left = full[start - 1] if start else ""
        right = full[end] if end < len(full) else ""
        if _is_cjk(left) and _is_cjk(right):
            drops.update(range(start, end))
    if not drops:
        return 0
    removed = 0
    offset = 0
    for node, text in zip(nodes, texts, strict=True):
        keep = "".join(
            char
            for index, char in enumerate(text)
            if (offset + index) not in drops
        )
        offset += len(text)
        if keep != text:
            removed += len(text) - len(keep)
            node.replace_with(NavigableString(keep))
    return removed
