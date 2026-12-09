"""HTML post-processing: repair PDF extraction artifacts (spec §7.4).

BeautifulSoup-based pipeline. Task 4 implements the first stage — line-wrap
join, intra-word hyphenation, and CJK whitespace. Later tasks append stages
(running furniture, heading mapping, chapter splitting, images) inside
:func:`repair_document`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, Doctype, FeatureNotFound, NavigableString, Tag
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

# Comment/Doctype/PI subclasses are yielded by ``find_all(string=True)`` but are
# not visible text, so the node walks below skip them.
_MARKUP = (Comment, Doctype, ProcessingInstruction)

_CJK_SPACE_RUN = re.compile(r"\s+")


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


def repair_document(html: str, lang: Lang, cfg: Config) -> tuple[str, PostStats]:
    """Repair an HTML fragment, returning the fragment and stage counters.

    The result is the contents of the parser's ``<body>`` with no
    ``<html>``/``<head>``/``<body>`` wrapper — the wrapper is added by the
    packaging stage (Task 6). When the parser synthesised no ``<body>``, the
    input fragment is returned unchanged.
    """
    soup = _parse(html)
    stats = _join_wrapped_lines(soup, lang)
    # Extension points for later stages, run in order:
    #   stats.furniture_removed = _remove_furniture(soup, stats)   # Task 5
    #   stats.headings_mapped = _map_headings(soup, lang, stats)   # Task 6
    #   stats.chapters_split = _split_chapters(soup, cfg, stats)   # Task 6
    body = soup.body
    fragment = "".join(str(child) for child in body.contents) if body else str(soup)
    return fragment, stats


def _parse(html: str) -> BeautifulSoup:
    """Parse with ``lxml``, falling back to the stdlib parser."""
    try:
        return BeautifulSoup(html, "lxml")
    except FeatureNotFound:  # lxml missing (e.g. slim install) -> stdlib parser
        return BeautifulSoup(html, "html.parser")


def _join_wrapped_lines(soup: BeautifulSoup, lang: Lang) -> PostStats:
    """Stage 1: merge paragraphs split by PDF line wraps and fix CJK spacing.

    CJK whitespace is stripped regardless of ``lang`` (it only ever removes
    spaces sitting between two ideographs); ``lang`` picks the join separator.
    """
    stats = PostStats()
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
