"""Convert LaTeX formula spans in extraction HTML to MathML (spec §7.3 MATH stage).

Docling exports formulas as literal ``$...$`` / ``$$...$$`` text (probe, docling
2.157: block spans arrive as ``<p>$$<br>\\frac{a}{b}<br>$$</p>``). E-readers can
render MathML natively but show dollar signs for LaTeX, so each convertible span
becomes a ``<math>`` element; anything that fails conversion — malformed LaTeX,
currency like ``$5 and $100``, spans crossing markup — is left as literal text
rather than mangled.
"""

from __future__ import annotations

import html as html_module
import re

import latex2mathml.converter

# ``$$content$$`` with no nested dollars; <br> wrappers are stripped later.
_BLOCK_RE = re.compile(r"\$\$(?P<latex>(?:(?!\$\$)[^$])+)\$\$")
# ``$content$`` on one line: no space after the opening or before the closing
# dollar, digits never delimit (currency), no escape backslash, no tags inside.
_INLINE_RE = re.compile(r"(?<![\\\d$])\$(?!\s)(?P<latex>[^\s$][^$\n]*?[^\s$]?)\$(?![\d])")
# Regions whose contents must survive untouched.
_PROTECT_RE = re.compile(r"(?is)<(pre|code|script|style|math)\b.*?</\1\s*>|<!--.*?-->")
_MARKER = "\x00m{index}\x01"
_TAG_RE = re.compile(r"<[^>]*>")
# latex2mathml emits bare ``&`` in <mi>/<mo> (probe) — illegal XML outside
# entities; every other special char arrives as a numeric reference.
_BARE_AMP_RE = re.compile(r"&(?!(?:[a-zA-Z][a-zA-Z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);)")


def convert_math(html: str) -> tuple[str, int]:
    """Replace convertible LaTeX spans with MathML; return (html, converted count)."""
    regions: list[str] = []

    def protect(match: re.Match[str]) -> str:
        regions.append(match.group(0))
        return _MARKER.format(index=len(regions) - 1)

    def convert_block(match: re.Match[str]) -> str:
        mathml = _to_mathml(match.group("latex"), "block")
        return match.group(0) if mathml is None else mathml

    def convert_inline(match: re.Match[str]) -> str:
        mathml = _to_mathml(match.group("latex"), "inline")
        return match.group(0) if mathml is None else mathml

    body = _PROTECT_RE.sub(protect, html)
    body, _blocks = _BLOCK_RE.subn(convert_block, body)

    out: list[str] = []
    pos = 0
    for tag in _TAG_RE.finditer(body):
        out.append(_INLINE_RE.sub(convert_inline, body[pos : tag.start()]))
        out.append(tag.group(0))
        pos = tag.end()
    out.append(_INLINE_RE.sub(convert_inline, body[pos:]))

    html_out = "".join(out)
    converted = len(re.findall(r"<math\b", html_out))
    for index, region in enumerate(regions):
        html_out = html_out.replace(_MARKER.format(index=index), region)
    return html_out, converted


def _to_mathml(latex: str, display: str) -> str | None:
    source = re.sub(r"<br\s*/?>", "\n", latex)
    if "<" in source or ">" in source or "\x00" in source:
        return None
    source = html_module.unescape(source).strip()
    if not source or re.fullmatch(r"[\d.,]+", source):
        # money like ``$1,000$`` is not a formula
        return None
    try:
        mathml = latex2mathml.converter.convert(source)
    except Exception:  # noqa: BLE001 - malformed LaTeX stays literal text
        return None
    if not mathml.startswith("<math"):
        return None
    mathml = _BARE_AMP_RE.sub("&amp;", mathml)
    if display == "block":
        mathml = mathml.replace('display="inline"', 'display="block"', 1)
    return mathml
