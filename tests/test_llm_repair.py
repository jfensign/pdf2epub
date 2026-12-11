"""Tests for the local-first LLM repair pass (spec §1, §1b).

No test here touches the network: every request is intercepted by monkeypatching
``llm_repair._open`` (the module's single door to the network, which is why the
module builds one no-redirect opener instead of calling ``urlopen`` at the call site).
"""

import base64
import io
import json
from dataclasses import replace
from email.message import Message as HTTPMessage
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler

import pytest

from pdf2epub import llm_repair
from pdf2epub.config import Config
from pdf2epub.llm_repair import (
    SYSTEM,
    RepairReport,
    chunk_html,
    enabled,
    parse_edits,
    repair_html,
)


def make_cfg(tmp_path, **overrides):
    """A Config with every directory under ``tmp_path`` plus the LLM knobs overridden."""
    cfg = Config(
        inbox=tmp_path / "inbox",
        library=tmp_path / "library",
        quarantine=tmp_path / "quarantine",
        work=tmp_path / "work",
        db=tmp_path / "work" / "jobs.sqlite3",
        epubcheck_jar=tmp_path / "epubcheck.jar",
    )
    return replace(cfg, **overrides)


def reply(content):
    """A fake opener response carrying one assistant message."""
    return io.BytesIO(
        json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    )


def fake_urlopen(monkeypatch, contents, *, errors=None):
    """Patch ``llm_repair._open`` to answer with ``contents`` in order.

    Returns ``(requests, calls)``: the captured :class:`Request` objects and the
    list of timeout kwargs, so a test can assert on both request bodies and transport.
    """
    requests, timeouts = [], []
    queue = list(contents)
    failures = list(errors or [])

    def _open(req, timeout=None):
        requests.append(req)
        timeouts.append(timeout)
        if failures:
            raise failures.pop(0)
        return reply(queue.pop(0) if queue else contents[-1])

    monkeypatch.setattr(llm_repair, "_open", _open)
    return requests, timeouts


def body(request):
    """The decoded JSON body of a captured request."""
    return json.loads(request.data.decode("utf-8"))


# --------------------------------------------------------------------------- #
# Part B: the text pass
# --------------------------------------------------------------------------- #


def test_enabled_only_with_base_url(tmp_path):
    assert enabled(make_cfg(tmp_path)) is False
    assert enabled(make_cfg(tmp_path, llm_base_url="http://127.0.0.1:8080/v1")) is True


def test_non_http_base_url_never_reaches_the_network(tmp_path, monkeypatch):
    """A mistyped scheme must fail before urllib is asked to open anything.

    ``urlopen`` happily opens ``file:`` URLs, so a typo in an env var would otherwise
    become "POST the prompt to a local path".
    """
    requests, _ = fake_urlopen(monkeypatch, ['{"edits":[]}'])
    cfg = make_cfg(tmp_path, llm_base_url="file:///tmp/v1")

    with pytest.raises(llm_repair.BadResponse, match="must be http\\(s\\)"):
        llm_repair._endpoint(cfg)

    # And the pass itself fails open: unchanged HTML, no request sent.
    out, report = repair_html("<p>text</p>", cfg)
    assert (out, report.applied, requests) == ("<p>text</p>", 0, [])


def test_opener_has_no_way_to_follow_a_redirect():
    """The opener must not be able to replay our bearer token at another host.

    A 3xx from a proxy would otherwise be followed with ``Authorization: Bearer
    <llm_api_key>`` intact, so the opener installs our refusing handler and no
    redirect handler at all -- the default one being present would mean redirects
    are still followed.
    """
    handlers = llm_repair._OPENER.handlers  # type: ignore[attr-defined]  # documented urllib internals
    assert any(type(h) is llm_repair._NoRedirect for h in handlers), handlers
    assert sum(isinstance(h, HTTPRedirectHandler) for h in handlers) == 1, (
        "the default redirect handler must not still be installed"
    )


def test_redirect_response_is_not_applied(tmp_path, monkeypatch):
    """A server that answers 302 ends the pass, quietly, with nothing published."""
    from urllib.error import HTTPError

    def _redirect(req, timeout):
        raise HTTPError(req.full_url, 302, "Found to somewhere else", HTTPMessage(), None)

    monkeypatch.setattr(llm_repair, "_open", _redirect)
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")

    out, report = repair_html("<p>text</p>", cfg)
    assert out == "<p>text</p>"
    assert (report.applied, report.skipped) == (0, 0)


def test_happy_path_applies_edits(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1", llm_model="qwen")
    requests, _ = fake_urlopen(
        monkeypatch,
        [json.dumps({"edits": [
            {"find": "complitely", "replace": "completely", "why": "typo"},
            {"find": "  ,", "replace": ",", "why": "stray space"},
        ]})],
    )
    html = "<h1>T</h1><p>It is complitely  , wrong.</p>"

    out, report = repair_html(html, cfg)

    assert out == "<h1>T</h1><p>It is completely, wrong.</p>"
    assert isinstance(report, RepairReport)
    assert (report.applied, report.skipped) == (2, 0)
    assert report.model == "qwen"
    assert report.base_url == "http://h/v1"
    assert [e["why"] for e in report.edits] == ["typo", "stray space"]
    assert all(e["page"] is None for e in report.edits)
    # OpenAI-compatible request shape: /v1/chat/completions, temperature 0, json mode.
    assert requests[0].full_url == "http://h/v1/chat/completions"
    sent = body(requests[0])
    assert sent["model"] == "qwen"
    assert sent["temperature"] == 0
    assert sent["response_format"] == {"type": "json_object"}
    assert sent["messages"][0] == {"role": "system", "content": SYSTEM}
    assert html in sent["messages"][1]["content"]


def test_non_substring_find_is_skipped(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    fake_urlopen(
        monkeypatch,
        [json.dumps({"edits": [
            {"find": "not in the document", "replace": "x", "why": "hallucination"},
            {"find": "wrong", "replace": "right", "why": "typo"},
        ]})],
    )
    out, report = repair_html("<p>a wrong word</p>", cfg)
    assert out == "<p>a right word</p>"
    assert (report.applied, report.skipped) == (1, 1)


def test_code_fenced_reply_parsed(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    fake_urlopen(
        monkeypatch,
        ['```json\n{"edits":[{"find":"one","replace":"two","why":"why"}]}\n```'],
    )
    out, report = repair_html("<p>one</p>", cfg)
    assert out == "<p>two</p>"
    assert report.applied == 1


def test_bad_json_retries_then_skips(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    requests, _ = fake_urlopen(monkeypatch, ["not json at all", "still not json"])
    html = "<p>text</p>"

    out, report = repair_html(html, cfg)

    assert out == html
    assert (report.applied, report.skipped) == (0, 0)
    assert len(requests) == 2, "one retry, without response_format, then give up"
    assert body(requests[0]).get("response_format") == {"type": "json_object"}
    assert "response_format" not in body(requests[1])


def test_timeout_skips(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1", llm_timeout=7)
    _, timeouts = fake_urlopen(
        monkeypatch, [], errors=[URLError("timed out"), URLError("timed out")]
    )
    html = "<p>text</p>"

    out, report = repair_html(html, cfg)

    assert out == html
    assert (report.applied, report.skipped) == (0, 0)
    assert timeouts and all(t == 7 for t in timeouts), "cfg.llm_timeout reaches urlopen"


def test_max_edits_cap(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1", llm_max_edits=2)
    fake_urlopen(
        monkeypatch,
        [json.dumps({"edits": [
            {"find": "a", "replace": "A", "why": "1"},
            {"find": "b", "replace": "B", "why": "2"},
            {"find": "c", "replace": "C", "why": "3"},
        ]})],
    )
    out, report = repair_html("<p>a b c</p>", cfg)
    assert out == "<p>A B c</p>", "the budget stops at the cap, in array order"
    assert (report.applied, report.skipped) == (2, 1)


def test_bearer_header_iff_key(tmp_path, monkeypatch):
    payload = json.dumps({"edits": []})
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    requests, _ = fake_urlopen(monkeypatch, [payload])
    repair_html("<p>x</p>", cfg)
    assert requests[0].get_header("Authorization") is None

    with_key = replace(cfg, llm_api_key="sk-secret")
    requests2, _ = fake_urlopen(monkeypatch, [payload])
    repair_html("<p>x</p>", with_key)
    assert requests2[0].get_header("Authorization") == "Bearer sk-secret"
    # The key is a transport header only: it must not appear in the report.
    _, report = repair_html("<p>x</p>", with_key)
    assert "sk-secret" not in json.dumps(report.__dict__)


def test_chunking_multiple_calls(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1", llm_chunk_chars=120)
    requests, _ = fake_urlopen(
        monkeypatch,
        [
            json.dumps({"edits": [{"find": "alphaerr", "replace": "alpha", "why": "a"}]}),
            json.dumps({"edits": [{"find": "betaerr", "replace": "beta", "why": "b"}]}),
        ],
    )
    html = (
        "<h2>One</h2><p>" + "alphaerr " + "x" * 150 + "</p>"
        "<h2>Two</h2><p>" + "betaerr " + "y" * 150 + "</p>"
    )

    out, report = repair_html(html, cfg)

    assert len(requests) == 2, "one call per chunk"
    assert "alpha" in out and "alphaerr" not in out
    assert "beta" in out and "betaerr" not in out
    assert report.applied == 2


def test_chunk_html_splits_before_headings():
    html = "<h1>t</h1>" + "a" * 100 + "<h2>s</h2>" + "b" * 100
    chunks = chunk_html(html, 120)
    assert len(chunks) == 2
    assert all(len(c) <= 120 for c in chunks)
    assert "".join(chunks) == html, "chunking never loses characters"
    assert chunks[1].startswith("<h2>")
    assert chunk_html(html, 10_000) == [html]


def test_chunk_html_keeps_oversized_block_whole():
    html = "<h1>t</h1>" + "a" * 500
    assert chunk_html(html, 50) == [html], "an unsplittable block ships as one chunk"


def test_parse_edits_is_lenient_but_never_raises():
    assert parse_edits('{"edits":[{"find":"a","replace":"b","why":"c"}]}') == [
        {"find": "a", "replace": "b", "why": "c"}
    ]
    assert parse_edits("prose before ```json\n{\"edits\":[]}\n``` after") == []
    assert parse_edits("total garbage") == []
    assert parse_edits("") == []
    assert parse_edits('{"no_edits_key":1}') == []
    assert parse_edits('{"edits":"not a list"}') == []


def test_malformed_edit_entries_are_skipped(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    fake_urlopen(
        monkeypatch,
        [json.dumps({"edits": [
            {"find": "one"},                       # missing replace/why
            {"find": "two", "replace": 3, "why": "n"},  # non-str replace
            {"find": "three", "replace": "T", "why": "ok"},
        ]})],
    )
    out, report = repair_html("<p>one two three</p>", cfg)
    assert out == "<p>one two T</p>"
    assert (report.applied, report.skipped) == (1, 2)


def test_empty_edits_reply_is_not_a_retry(tmp_path, monkeypatch):
    """A clean ``{"edits": []}`` is a valid answer: no retry, no skip."""
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")
    requests, _ = fake_urlopen(monkeypatch, ['{"edits":[]}'])
    out, report = repair_html("<p>fine</p>", cfg)
    assert out == "<p>fine</p>"
    assert (report.applied, report.skipped) == (0, 0)
    assert len(requests) == 1


def test_repair_html_never_raises(tmp_path, monkeypatch):
    """A model server that answers with something absurd cannot kill a conversion."""
    cfg = make_cfg(tmp_path, llm_base_url="http://h/v1")

    def _boom(req, timeout=None):
        raise RuntimeError("unexpected transport explosion")

    monkeypatch.setattr(llm_repair, "_open", _boom)
    html = "<p>text</p>"
    out, report = repair_html(html, cfg)
    assert out == html
    assert report.applied == 0
# --------------------------------------------------------------------------- #
# Part C: the vision layout pass
# --------------------------------------------------------------------------- #


LAYOUT_HTML = (
    '<div data-page="1"><p>Alpha chapter one</p></div>'
    '<div data-page="2"><p>Beta chapter two</p></div>'
)


@pytest.fixture
def pymupdf_module():
    """PyMuPDF, skipped when the extract extra is not installed."""
    return pytest.importorskip("pymupdf")


def layout_cfg(tmp_path, **overrides):
    """Config with both layout switches on unless a test overrides them."""
    return make_cfg(
        tmp_path,
        llm_base_url="http://h/v1",
        llm_model="qwen",
        llm_layout=True,
        **overrides,
    )


def fake_render(monkeypatch):
    """Patch ``render_page`` so no test needs a real PDF; records page numbers."""
    seen = []

    def _render(src_pdf, page_no, max_edge=1024):
        seen.append(page_no)
        return b"\xff\xd8jpeg" + str(page_no).encode()

    monkeypatch.setattr(llm_repair, "render_page", _render)
    return seen


def test_layout_enabled_requires_base_url_and_flag(tmp_path):
    assert llm_repair.layout_enabled(make_cfg(tmp_path)) is False
    assert llm_repair.layout_enabled(make_cfg(tmp_path, llm_base_url="http://h/v1")) is False
    assert llm_repair.layout_enabled(make_cfg(tmp_path, llm_layout=True)) is False
    assert llm_repair.layout_enabled(layout_cfg(tmp_path)) is True


def test_page_fragments_splits_by_data_page():
    fragments = llm_repair.page_fragments(LAYOUT_HTML)
    assert [page for page, _ in fragments] == [1, 2]
    assert "Alpha chapter one" in fragments[0][1]
    assert fragments[0][1].startswith("<div")
    assert "Beta chapter two" in fragments[1][1]


def test_page_fragments_empty_without_markers():
    assert llm_repair.page_fragments("<html><body><p>no markers</p></body></html>") == []


def test_page_fragments_groups_repeated_markers_in_document_order():
    html = (
        '<div data-page="2"><p>second page</p></div>'
        '<div data-page="1"><p>first page</p></div>'
        '<div data-page="2"><p>more second page</p></div>'
    )
    fragments = llm_repair.page_fragments(html)
    assert [page for page, _ in fragments] == [2, 1]  # first-appearance order
    assert "second page" in fragments[0][1]
    assert "more second page" in fragments[0][1]


def test_repairs_applied_per_page_with_visual_verify(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    seen = fake_render(monkeypatch)
    propose = json.dumps(
        {
            "edits": [
                {
                    "find": "Alpha chapter one",
                    "replace": "Alpha Chapter One",
                    "why": "heading lost",
                }
            ]
        }
    )
    requests, _ = fake_urlopen(
        monkeypatch,
        [propose, json.dumps({"issues": ["heading level lost"]}), '{"edits": []}'],
    )

    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert "Alpha Chapter One" in out
    assert seen == [1, 2]  # data-page numbers, in document order
    assert len(requests) == 3  # page 1 propose + verify, page 2 propose
    assert entries[0]["page"] == 1
    assert entries[0]["applied"] == 1
    assert entries[0]["verified"] is True
    assert entries[0]["issues"] == ["heading level lost"]  # logged only, never applied
    assert entries[1]["applied"] == 0
    assert "<h2" not in out  # the model may propose text, never new structure


def test_verify_request_shows_edited_fragment_and_image(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path, llm_vision_model="vision-model")
    fake_render(monkeypatch)
    propose = json.dumps({"edits": [{"find": "Alpha", "replace": "ALPHA", "why": "x"}]})
    requests, _ = fake_urlopen(monkeypatch, [propose, json.dumps({"issues": []})])

    llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    second = body(requests[1])
    assert second["model"] == "vision-model"
    parts = second["messages"][1]["content"]
    assert parts[0]["type"] == "text"
    assert "ALPHA chapter one" in parts[0]["text"]  # the edited fragment
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert second["temperature"] == 0


def test_non_substring_find_skipped_on_page(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    fake_render(monkeypatch)
    propose = json.dumps({"edits": [{"find": "not in the html", "replace": "x", "why": "?"}]})
    requests, _ = fake_urlopen(monkeypatch, [propose])

    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert out == LAYOUT_HTML
    assert entries[0]["applied"] == 0 and entries[0]["skipped"] == 1
    assert len(requests) == 2  # one proposal per page, and no verify: nothing applied


def test_layout_shares_edit_budget_across_pages(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path, llm_max_edits=1)
    fake_render(monkeypatch)
    first = json.dumps({"edits": [{"find": "Alpha", "replace": "A", "why": "x"}]})
    second = json.dumps({"edits": [{"find": "Beta", "replace": "B", "why": "x"}]})
    fake_urlopen(monkeypatch, [first, json.dumps({"issues": []}), second])

    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert "A chapter one" in out and "Beta" in out  # global budget: only the first edit
    assert entries[0]["applied"] == 1
    assert entries[1]["applied"] == 0 and entries[1]["skipped"] == 1


def test_page_cap_skips_extra_pages(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path, llm_layout_max_pages=1)
    seen = fake_render(monkeypatch)
    propose = json.dumps({"edits": [{"find": "Alpha", "replace": "A", "why": "x"}]})
    fake_urlopen(monkeypatch, [propose, json.dumps({"issues": []})])

    _, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert seen == [1]  # the over-cap page is never rendered
    assert [entry["page"] for entry in entries] == [1, 2]
    assert entries[1]["skipped_reason"] == "over-max-pages"
    assert entries[1]["applied"] == 0


def test_vision_error_skips_page(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    fake_render(monkeypatch)
    fake_urlopen(monkeypatch, ["{}"], errors=[URLError("boom"), URLError("boom")])

    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert out == LAYOUT_HTML
    assert entries[0]["page"] == 1
    assert entries[0]["skipped_reason"] == "model-error"
    assert entries[0]["applied"] == 0


def test_missing_fitz_skips_whole_pass(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)

    def _boom():
        raise ImportError("no pymupdf")

    monkeypatch.setattr(llm_repair, "_import_fitz", _boom)
    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)
    assert out == LAYOUT_HTML and entries == []


def test_render_page_returns_jpeg_within_max_edge(tmp_path, pymupdf_module):
    pdf = tmp_path / "two.pdf"
    doc = pymupdf_module.open()
    doc.new_page(width=612, height=792)
    doc.new_page(width=400, height=300)
    doc.save(pdf)
    doc.close()

    image = llm_repair.render_page(pdf, 1)
    assert image[:2] == b"\xff\xd8"
    pixmap = pymupdf_module.Pixmap(image)
    assert max(pixmap.width, pixmap.height) <= 1024

    small = llm_repair.render_page(pdf, 2, max_edge=200)
    assert max(pymupdf_module.Pixmap(small).width, pymupdf_module.Pixmap(small).height) <= 200


def test_render_page_out_of_range_raises(tmp_path, pymupdf_module):
    pdf = tmp_path / "one.pdf"
    doc = pymupdf_module.open()
    doc.new_page()
    doc.save(pdf)
    doc.close()

    with pytest.raises(IndexError):
        llm_repair.render_page(pdf, 4)


def test_render_failure_skips_that_page_only(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    seen = []

    def _render(src_pdf, page_no, max_edge=1024):
        seen.append(page_no)
        if page_no == 1:
            raise RuntimeError("bad page")
        return b"\xff\xd8jpeg"

    monkeypatch.setattr(llm_repair, "render_page", _render)
    requests, _ = fake_urlopen(monkeypatch, ['{"edits": []}'])

    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    assert out == LAYOUT_HTML
    assert seen == [1, 2]  # the first page failed, the second still got its proposal
    assert entries[0]["skipped_reason"] == "render-error"
    assert len(requests) == 1


def test_vision_chat_sends_image_parts_and_falls_back_to_text_model(
    tmp_path, monkeypatch
):
    cfg = layout_cfg(tmp_path, llm_vision_model="")
    requests, timeouts = fake_urlopen(monkeypatch, ['{"edits": []}'])

    llm_repair.vision_chat("look at this page", b"\xff\xd8img", cfg)

    payload = body(requests[0])
    assert payload["model"] == "qwen"  # empty llm_vision_model reuses llm_model
    parts = payload["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "look at this page"}
    assert parts[1]["image_url"]["url"] == (
        "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8img").decode("ascii")
    )
    assert timeouts == [120]


def test_repair_layout_never_raises_on_unexpected_failure(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    fake_render(monkeypatch)

    def _boom(req, timeout=None):
        raise RuntimeError("unexpected transport explosion")

    monkeypatch.setattr(llm_repair, "_open", _boom)
    out, entries = llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)
    assert out == LAYOUT_HTML
    assert all(entry["applied"] == 0 for entry in entries)


def test_layout_prompt_asks_for_the_edit_contract(tmp_path, monkeypatch):
    cfg = layout_cfg(tmp_path)
    fake_render(monkeypatch)
    requests, _ = fake_urlopen(monkeypatch, ['{"edits": []}'])

    llm_repair.repair_layout(LAYOUT_HTML, tmp_path / "book.pdf", cfg)

    parts = body(requests[0])["messages"][1]["content"]
    assert "Alpha chapter one" in parts[0]["text"]
    assert '{"edits":[]}' in body(requests[0])["messages"][0]["content"]
