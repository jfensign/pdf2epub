"""Local-first LLM repair: conservative cleaner via any OpenAI-compatible endpoint.

The model is kept in a proposal channel (spec §1, non-goal §7): it may only return
JSON ``{"edits":[{"find","replace","why"}]}`` objects, and this module applies an
edit only when ``find`` is a verbatim substring of the HTML we just sent. We never
execute model-written code, never use regex from a reply, and never let a sick
model server fail a conversion — every failure mode degrades to "ship unrepaired".

Works unmodified against llama.cpp ``llama-server`` (``/v1``), Ollama
(``http://host:11434/v1``), llama-swap (routes on ``cfg.llm_model``) and hosted
OpenAI. ``urlopen`` is imported by name at module level so tests can monkeypatch it.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pdf2epub.postprocess import _page_elements, _parse

log = logging.getLogger("pdf2epub.llm_repair")

# Design §1, verbatim. The contract is the safety property: keep it word-for-word.
SYSTEM = (
    "You are a conservative document post-processing cleaner. You receive"
    " post-processed document text and return ONLY a JSON object"
    ' {"edits":[{"find","replace","why"}]} — no prose. Rules: fix only'
    " unambiguous errors (broken words, stray artifacts, obvious typos); find"
    " MUST be a verbatim substring of the given text; never rewrite style or"
    " substance; never add information; when unsure, return {\"edits\":[]}."
)

_HEADING = re.compile(r"<h[1-6][\s/>]", re.IGNORECASE)
_ALLOWED_SCHEMES = ("http", "https")
_FENCE = re.compile(r"```[a-zA-Z0-9_-]*")

# §1b: the same contract, plus what a vision model is allowed to notice about layout.
SYSTEM_LAYOUT = SYSTEM + (
    " This page of the source document is attached as an image: use it only to"
    " decide whether the HTML has lost structure (heading levels, a paragraph"
    " that should be a table, column reading order, running headers or footers"
    " kept as body text, hyphenation joins). Still reply with the same"
    ' {"edits":[{"find","replace","why"}]} object and nothing else.'
)

# §1b: the verification round. Its answers are logged, never applied.
VERIFY_SYSTEM = (
    "You are a conservative document post-processing reviewer. A page of the"
    " source document is attached as an image, together with the HTML we propose"
    " to ship for it after a cleaning pass. Reply ONLY with a JSON object"
    ' {"issues":["..."]} — no prose — listing each remaining mismatch with the'
    " image: lost structure, damaged markup, or text that no longer matches the"
    ' page. When the HTML looks right, return {"issues":[]}.'
)


class BadResponse(RuntimeError):
    """The endpoint answered, but not with the shape we asked for.

    Distinct from a transport error so a caller can retry a malformed reply the
    same way it retries a bad JSON edit list, without mistaking it for a server
    that is not running at all.
    """


@dataclass
class RepairReport:
    """What one text repair pass did. Safe to serialise: it holds no API key."""

    model: str
    base_url: str  # the endpoint we called; the key lives in a header, never here
    applied: int = 0
    skipped: int = 0
    edits: list[dict] = field(default_factory=list)


def enabled(cfg) -> bool:
    """The pass is opt-in: configuring a base URL is the only switch it needs."""
    return bool(cfg.llm_base_url)


class _NoRedirect(HTTPRedirectHandler):
    """Refuse to replay a request at whatever host a 3xx points at.

    Every request this module makes carries ``Authorization: Bearer <llm_api_key>``,
    and the base URL comes from the environment, so following a redirect would hand
    that token to a host we were never told to talk to. Returning ``None`` is urllib's
    signal for "do not follow", which surfaces the 3xx to the caller as
    :class:`urllib.error.HTTPError` -- and a failed repair pass publishes the book
    as-is, which is always better than leaking the key.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


# One opener for the whole module. The handler above subclasses the default redirect
# handler on purpose: build_opener() refuses to install two handlers whose class is
# already present, and identity-matching a subclass is how it stays out of the way.
_OPENER = build_opener(_NoRedirect)


def _open(request: Request, timeout: float):
    """Send a prepared request. The module's only door to the network.

    Bandit's ``B310`` audit lives here because this is the one place a URL is opened,
    and the scheme was already checked by :func:`_endpoint` before any request was
    built -- ``file:`` and friends cannot reach this function.
    """
    return _OPENER.open(request, timeout=timeout)  # noqa: B310  # scheme checked by _endpoint


def _endpoint(cfg) -> str:
    """The chat-completions URL for a configured base (``.../v1`` or bare root).

    Only ``http``/``https`` are accepted: the base URL comes from the environment, and
    a typo such as ``file:///v1`` must never reach the URL opener.
    """
    url = cfg.llm_base_url.strip()
    scheme = urlparse(url).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise BadResponse(f"llm base URL must be http(s), got scheme {scheme or 'none'!r}")
    return url.rstrip("/") + "/chat/completions"


def _model_for(cfg, model: str | None, images: list[bytes] | None) -> str:
    """The model name for one request; vision calls fall back to the vision model."""
    if model:
        return model
    if images:
        return cfg.llm_vision_model or cfg.llm_model
    return cfg.llm_model


def _b64(image: bytes) -> str:
    """JPEG bytes as the base64 payload of a ``data:image/jpeg`` URL."""
    return base64.b64encode(image).decode("ascii")


def _completion(
    prompt: str,
    cfg,
    *,
    model: str | None = None,
    images: list[bytes] | None = None,
    system: str = SYSTEM,
    response_format: bool = False,
) -> str:
    """One chat-completions call; returns the assistant message content verbatim.

    Raises :class:`urllib.error.URLError` / :class:`OSError` on transport trouble and
    :class:`KeyError` / :class:`ValueError` when the server answers with something
    that is not the shape we asked for. Callers decide whether that is fatal.
    """
    if images:
        content: object = [{"type": "text", "text": prompt}] + [
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/jpeg;base64," + _b64(image)
                },
            }
            for image in images
        ]
    else:
        content = prompt
    payload: dict = {
        "model": _model_for(cfg, model, images),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "temperature": 0,
    }
    if response_format:
        # Local servers vary in how well they honour this; the caller retries without.
        payload["response_format"] = {"type": "json_object"}

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg.llm_api_key:
        headers["Authorization"] = f"Bearer {cfg.llm_api_key}"
    request = Request(_endpoint(cfg), data=body, headers=headers, method="POST")
    with _open(request, cfg.llm_timeout) as response:
        raw_body = response.read().decode("utf-8", "replace")
    try:
        data = json.loads(raw_body)
        return data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        # The body is never echoed: a proxy may reflect our own prompt into it.
        raise BadResponse(
            f"unexpected chat-completions reply: {type(exc).__name__}"
        ) from exc


def chat(prompt: str, cfg, *, model: str | None = None, images: list[bytes] | None = None) -> str:
    """Ask the configured endpoint one question. Transport errors propagate."""
    return _completion(prompt, cfg, model=model, images=images, response_format=True)


def _parse_edits_or_none(raw: str) -> list[dict] | None:
    """Extract the ``edits`` array, or ``None`` when the reply is not JSON at all.

    The ``None``/``[]`` distinction matters: ``None`` means "this reply is garbage,
    retry it", while ``[]`` is a perfectly good answer meaning "nothing to fix".
    """
    text = raw.strip()
    if "```" in text:
        text = _FENCE.sub("", text).replace("```", "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    edits = payload.get("edits")
    if edits is None:
        return []  # valid JSON, no edits to make
    return edits if isinstance(edits, list) else []


def parse_edits(raw: str) -> list[dict]:
    """Lenient reply parser: fenced code blocks and surrounding prose are ignored."""
    return _parse_edits_or_none(raw) or []


def _usable(edit: object) -> tuple[str, str, str] | None:
    """Return ``(find, replace, why)`` for a well-formed edit, else ``None``."""
    if not isinstance(edit, dict):
        return None
    find, replace, why = edit.get("find"), edit.get("replace"), edit.get("why")
    if not isinstance(find, str) or not isinstance(replace, str) or not find:
        return None
    return find, replace if isinstance(replace, str) else "", why if isinstance(why, str) else ""


def apply_edits(
    html: str, edits: list[dict], max_edits: int
) -> tuple[str, list[dict], list[dict]]:
    """Apply the accepted subset of ``edits`` to ``html``, in reply order.

    An edit is accepted only when it is well formed, still within the global
    ``max_edits`` budget, and its ``find`` is a verbatim substring of the *current*
    html — so an earlier edit cannot leave a later ``find`` stale without it being
    reported as skipped. Returns ``(html, accepted, skipped)``; skipped entries carry
    a ``reason`` for the audit trail.
    """
    accepted: list[dict] = []
    skipped: list[dict] = []
    for edit in edits:
        parsed = _usable(edit)
        if parsed is None:
            skipped.append({"edit": edit if isinstance(edit, dict) else str(edit),
                            "reason": "malformed"})
            continue
        find, replace, why = parsed
        if len(accepted) >= max(0, max_edits):
            skipped.append({"find": find, "why": why, "reason": "over-max-edits"})
            continue
        if find not in html:
            skipped.append({"find": find, "why": why, "reason": "not-verbatim-substring"})
            continue
        html = html.replace(find, replace, 1)
        accepted.append({"find": find, "replace": replace, "why": why})
    return html, accepted, skipped


def _propose(chunk: str, cfg) -> list[dict] | None:
    """Ask for edits for one chunk: JSON mode first, one retry without it, else None."""
    prompt = SYSTEM + "\n\n" + chunk
    for attempt, json_mode in enumerate((True, False), start=1):
        try:
            raw = _completion(prompt, cfg, response_format=json_mode)
        except (URLError, OSError, BadResponse, KeyError, IndexError, TypeError) as exc:
            log.warning("llm repair: %s (attempt %d, json_mode=%s)", exc, attempt, json_mode)
            continue
        edits = _parse_edits_or_none(raw)
        if edits is not None:
            return edits
        log.warning("llm repair: reply was not JSON (attempt %d, json_mode=%s)",
                    attempt, json_mode)
    return None


def chunk_html(html: str, max_chars: int) -> list[str]:
    """Split ``html`` before ``<h1>``–``<h6>`` boundaries into chunks of ≤ ``max_chars``.

    A single block larger than the limit is returned whole rather than cut mid-tag;
    concatenating the result always reproduces the input exactly.
    """
    if max_chars <= 0 or len(html) <= max_chars:
        return [html]
    cuts = [match.start() for match in _HEADING.finditer(html) if match.start() > 0]
    bounds = [0, *cuts, len(html)]
    blocks = [
        html[start:end]
        for start, end in itertools.pairwise(bounds)
        if start < end
    ]
    chunks: list[str] = []
    current = ""
    for block in blocks:
        if current and len(current) + len(block) > max_chars:
            chunks.append(current)
            current = block
        else:
            current += block
    if current:
        chunks.append(current)
    return chunks


def repair_html(html: str, cfg) -> tuple[str, RepairReport]:
    """Run the conservative cleaner over ``html``; never raises (spec §1).

    The worst outcome is the original HTML — possibly with the edits of the chunks
    that did answer — plus a report that says so. The EPUBCheck gate downstream is
    the real quality contract, so a sick model server must not fail a conversion.
    """
    report = RepairReport(model=cfg.llm_model, base_url=cfg.llm_base_url)
    if not enabled(cfg):
        return html, report
    try:
        for chunk in chunk_html(html, cfg.llm_chunk_chars):
            edits = _propose(chunk, cfg)
            if edits is None:
                continue  # counted as neither applied nor skipped: the model never answered
            remaining = max(0, cfg.llm_max_edits - report.applied)
            html, accepted, skipped = apply_edits(html, edits, remaining)
            report.applied += len(accepted)
            report.skipped += len(skipped)
            report.edits += [{"page": None, **edit} for edit in accepted]
    except Exception as exc:  # noqa: BLE001  # may never fail a book (spec 1)
        log.warning("llm repair: unexpected failure, shipping as-is: %s", exc)
    if report.applied or report.skipped:
        log.info("llm repair: %d edits applied, %d skipped", report.applied, report.skipped)
    return html, report


# --------------------------------------------------------------------------- #
# §1b: the opt-in vision layout pass
# --------------------------------------------------------------------------- #

# A 4x zoom on a small page is already more pixels than a vision model reads.
_MAX_RENDER_ZOOM = 4.0
_ISSUES_KEY = re.compile(r'"issues"\s*:\s*\[', re.DOTALL)


def _import_fitz():
    """Return the PyMuPDF module, preferring the modern ``pymupdf`` name.

    A lazy import, like the classifier: PyMuPDF is not a runtime dependency of
    this package (only of ``.[dev]``), and a missing one skips the layout pass
    instead of breaking it -- the text pass and the book itself are unaffected.
    """
    try:
        import pymupdf as module
    except ImportError:
        import fitz as module  # pre-1.24 distribution name
    return module


def _zoom_for(width: float, height: float, max_edge: int) -> float:
    """Zoom that keeps the longer page edge at or below ``max_edge`` pixels."""
    longer = max(float(width), float(height), 1.0)
    return max(0.1, min(max_edge / longer, _MAX_RENDER_ZOOM))


def render_page(src_pdf: str | Path, page_no: int, max_edge: int = 1024) -> bytes:
    """Rasterize one document page to JPEG, longest edge at most ``max_edge``.

    ``page_no`` is 1-based and refers to the document, because it comes from a
    ``data-page`` attribute and the conversion is a window of the file: page 7 of
    a book is index 6 of the file even when the book starts at page 3. Raises
    :class:`IndexError` when the document has no such page.
    """
    fitz = _import_fitz()
    with fitz.open(str(src_pdf)) as doc:
        index = page_no - 1
        if not 0 <= index < doc.page_count:
            raise IndexError(f"{src_pdf} has no page {page_no}")
        page = doc[index]
        scale = _zoom_for(float(page.rect.width), float(page.rect.height), max_edge)
        return page.get_pixmap(matrix=fitz.Matrix(scale, scale)).tobytes("jpeg")


def vision_chat(
    prompt: str, jpeg: bytes, cfg, *, system: str = "", model: str | None = None
) -> str:
    """One blocking chat completion with a page image attached; raises on failure.

    Same endpoint and credential as the text pass. The model is ``model``, else
    ``cfg.llm_vision_model``, else ``cfg.llm_model`` — so a text-only endpoint
    keeps using its text model and simply has less to say.
    """
    return _completion(
        prompt,
        cfg,
        model=model or cfg.llm_vision_model or cfg.llm_model,
        images=[jpeg],
        system=system or SYSTEM_LAYOUT,
        response_format=True,
    )


def _issues_or_none(raw: str) -> list[str] | None:
    """The ``issues`` array of a reply, or ``None`` when the reply is not JSON.

    ``None`` means "ask again"; an empty list means "the page looks right" — the
    same distinction the edit contract draws, so a silent model is never mistaken
    for a clean one.
    """
    text = raw.strip()
    if "```" in text:
        text = _FENCE.sub("", text).replace("```", "")
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            payload = json.loads(text[start : end + 1])
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("issues"), list):
            return [str(issue) for issue in payload["issues"]]
    match = _ISSUES_KEY.search(text)  # truncated JSON: take the array that is there
    if match is None:
        return None
    try:
        issues, _end = json.JSONDecoder().raw_decode(text, match.end() - 1)
    except ValueError:
        return None
    return [str(issue) for issue in issues] if isinstance(issues, list) else None


def layout_enabled(cfg) -> bool:
    """§1b gate: an endpoint *and* ``--llm-layout``. Opt-in, twice over by design."""
    return enabled(cfg) and bool(getattr(cfg, "llm_layout", False))


def page_fragments(html: str) -> list[tuple[int, str]]:
    """``(page_no, fragment_html)`` per ``data-page`` page, in document order.

    A page the classifier's heading staging split over several marked elements
    becomes one fragment, so the model is asked about a page exactly once.
    ``data-page`` is docling's own page provenance, so the numbers are the
    document's, not 1..N.
    """
    order: list[int] = []
    groups: dict[int, list] = {}
    for element in _page_elements(_parse(html)):
        try:
            page_no = int(str(element.get("data-page")).strip())
        except (TypeError, ValueError):
            continue  # a non-numeric marker is not a page we can render
        if page_no not in groups:
            groups[page_no] = []
            order.append(page_no)
        groups[page_no].append(element)
    return [
        (page_no, "".join(str(element) for element in groups[page_no]))
        for page_no in order
    ]


def _propose_layout(fragment: str, jpeg: bytes, cfg) -> list[dict] | None:
    """Ask the vision model about one page; ``None`` when it never answered."""
    for response_format in (True, False):  # JSON mode is not honoured everywhere
        try:
            text = _completion(
                fragment,
                cfg,
                images=[jpeg],
                system=SYSTEM_LAYOUT,
                response_format=response_format,
            )
        except (URLError, OSError, BadResponse, KeyError, IndexError, TypeError) as exc:
            log.warning("llm layout: page proposal failed (%s)", exc)
            return None
        edits = _parse_edits_or_none(text)
        if edits is not None:
            return edits
        log.warning("llm layout: retrying the page without response_format=json_object")
    return None


def _verify_page(fragment: str, jpeg: bytes, cfg) -> list[str] | None:
    """A second look at the *edited* page; its issues are logged, never acted on."""
    try:
        text = _completion(
            fragment,
            cfg,
            images=[jpeg],
            system=VERIFY_SYSTEM,
            response_format=True,
        )
    except (URLError, OSError, BadResponse, KeyError, IndexError, TypeError) as exc:
        log.warning("llm layout: verification failed (%s)", exc)
        return None
    return _issues_or_none(text)


def _layout_page(
    page_no: int, fragment: str, src_pdf: str | Path, cfg, budget: int
) -> tuple[str, dict]:
    """Propose, apply, verify one page. Never raises: a bad page is a skipped page."""
    entry: dict = {
        "page": page_no,
        "applied": 0,
        "skipped": 0,
        "verified": None,
        "issues": [],
        "edits": [],
    }
    try:
        jpeg = render_page(src_pdf, page_no)
    except Exception as exc:  # noqa: BLE001  # no page is worth the book
        log.warning("llm layout: page %d not rendered (%s)", page_no, exc)
        entry["skipped_reason"] = "render-error"
        return fragment, entry
    edits = _propose_layout(fragment, jpeg, cfg)
    if edits is None:
        entry["skipped_reason"] = "model-error"
        return fragment, entry
    new_fragment, accepted, skipped = apply_edits(fragment, edits, budget)
    entry["applied"] = len(accepted)
    entry["skipped"] = len(skipped)
    entry["edits"] = [{"page": page_no, **edit} for edit in accepted]
    if not accepted:
        return fragment, entry  # nothing changed, so there is nothing to re-check
    issues = _verify_page(new_fragment, jpeg, cfg)
    entry["verified"] = issues is not None
    entry["issues"] = issues or []
    for issue in entry["issues"]:
        log.info("llm layout: page %d: %s", page_no, issue)
    return new_fragment, entry


def _skipped_page(page_no: int, reason: str) -> dict:
    return {
        "page": page_no,
        "applied": 0,
        "skipped": 0,
        "verified": None,
        "issues": [],
        "edits": [],
        "skipped_reason": reason,
    }


def repair_layout(html: str, src_pdf: str | Path, cfg) -> tuple[str, list[dict]]:
    """Vision-checked structure repair per ``data-page`` page (§1b); never raises.

    The source PDF is what makes this pass worth its cost: the model sees the page
    as it was typeset, so it can spot a heading that became a paragraph. That is
    two vision calls per page, so it runs only when both ``llm_base_url`` and
    ``llm_layout`` are set. Pages go in document order, those past
    ``llm_layout_max_pages`` are recorded and left alone, and the edit budget is
    shared across the whole conversion.
    """
    report: list[dict] = []
    if not layout_enabled(cfg):
        return html, report
    try:
        _import_fitz()
    except Exception as exc:  # noqa: BLE001  # a broken wheel is still a skip
        log.warning("llm layout: skipped, PyMuPDF unavailable (%s)", exc)
        return html, report
    try:
        fragments = page_fragments(html)
        if not fragments:
            log.info("llm layout: no data-page markers to anchor pages, skipped")
            return html, report
        applied = 0
        for page_no, fragment in fragments:
            if len(report) >= cfg.llm_layout_max_pages:
                log.info("llm layout: page %d over the page cap, left alone", page_no)
                report.append(_skipped_page(page_no, "over-max-pages"))
                continue
            new_fragment, entry = _layout_page(
                page_no, fragment, src_pdf, cfg, max(0, cfg.llm_max_edits - applied)
            )
            if new_fragment != fragment:
                html = html.replace(fragment, new_fragment, 1)
            applied += entry["applied"]
            report.append(entry)
        total = sum(entry["applied"] for entry in report)
        if total:
            log.info("llm layout: %d edits applied", total)
    except Exception as exc:  # noqa: BLE001  # same rule: never fail a job
        log.warning("llm layout: unexpected failure, shipping as-is: %s", exc)
    return html, report
