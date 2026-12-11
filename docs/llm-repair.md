# LLM repair pass — engineering notes

Audience: someone changing `src/pdf2epub/llm_repair.py`. The user-facing text is
in `README.md` (*LLM assist*, *Known limitations*, *Quality gate*); this file records
how the module is built, why, and what is unverified.

Implements §1 (text repair) and §1b (vision layout check) of
`docs/2026-12-09-pdf2epub-design.md`.

## Shape

Two passes, one module, both non-fatal by contract:

| entry point | does | may raise |
| --- | --- | --- |
| `repair_html(html, cfg) -> (html, RepairReport)` | §1 text edits | never |
| `repair_layout(html, pdf, cfg, report) -> report` | §1b per-page vision | never |
| `chunk_html(html, max_chars)` | split on `data-page` windows | never |
| `apply_edits(html, edits, max_edits) -> (html, applied, skipped)` | the conservative gate | never |
| `enabled(cfg)` / `layout_enabled(cfg)` | the two opt-ins | never |

`repair_layout` mutates the `RepairReport` from `repair_html` rather than returning a
second one, so a single `llm-repair.json` describes both passes.

The module talks HTTP with the standard library only (`build_opener`, no `requests`,
no `openai`): the brief forbids new dependencies, and the endpoint is anything
serving OpenAI-compatible `/v1/chat/completions`. Three seams exist so the tests need
no network and no model:

- `_endpoint(cfg)` — validates the scheme allowlist and appends `chat/completions`.
- `_open(request, timeout)` — the only socket in the module; tests patch it.
- `_propose` / `_ask_json` — response parsing, tolerant of code fences and prose.

## The conservative rules (`apply_edits`)

An edit lands only if all of these hold; otherwise it is counted `skipped` and the
HTML is untouched:

1. `op == "replace"`, and `old` occurs **exactly once** in the document text.
2. `new` parses, and introduces no element outside the spine schema.
3. The replacement does not cross a `data-page` boundary.
4. The budget (`cfg.llm_max_edits`, default 200) is not exhausted.

Rule 1 is why a high `skipped` count is normal: a 7B model frequently paraphrases
`old` instead of quoting it. Do not "fix" that by matching fuzzily — a wrong
`replace` in book text is worse than no polish, and epubcheck will not catch it.

## Declining redirects

Every request carries `Authorization: Bearer $PDF2EPUB_LLM_API_KEY`, and the base URL
comes from the environment. `_NoRedirect(HTTPRedirectHandler)` returns `None` from
`redirect_request`, urllib's documented way to decline a 3xx: the client raises
`HTTPError` instead of replaying the token at whatever host answered. That is also
what closes bandit's `B310` on this file; the one remaining `noqa: B310` sits on the
`_OPENER.open` line and names the scheme check in `_endpoint` as its control. Keep
the opener unused for anything else — it exists for this request path.

## Deliberate `except Exception`

`_import_fitz` and both pass entry points catch `Exception` broadly. Spec §1/§1b
require that no failure mode of this module — not `ImportError`, not a broken wheel,
not a bug here — may fail a conversion, which a narrower handler cannot promise. The
epubcheck gate downstream is the quality contract; a repair pass that cannot run must
cost the polish and nothing else. `ruff`'s `BLE001` was disabled per-line rather than
globally.

## What is not verified

- **`data-page` is docling-only.** `_pages()` reads it, and only docling's HTML export
  writes it (`worker.py:214` warns when it is absent). On the markdown and fitz routes
  there are no page markers: the layout pass logs `no data-page markers to anchor
  pages, skipped`, and `chunk_html` returns the whole document as one window — above
  `llm_chunk_chars`, so every chunk request is too large and the pass fails open.
  Fixing this belongs to the export adapter, not to this module.
- **`PyMuPDF` is not in the worker image** (it is in the `dev` extra only), so
  `PDF2EPUB_LLM_LAYOUT=1` is inert in Docker. `render_page` has therefore never run in
  the environment that matters.
- **No real model has ever been called.** Every test drives `_open` with a fake. Prompt
  shape, per-page latency, and token cost are unmeasured. Before trusting either pass,
  run one corpus book with `llama-server` or Ollama and read `llm-repair.json`.

## Changing it

```bash
QUALITY_GATE_TESTS='-k llm_repair' ./scripts/quality-gate.sh --venv --lint --bandit  # ~35s
./scripts/quality-gate.sh                                                            # full suite
./scripts/quality-gate.sh --image                                                    # in the image
```

The container is the authority: it runs 300 tests where the host venv runs 298 (two
skip without the image/OCR stack). `tests/test_llm_repair.py` is the spec for the
rules above — 36 tests, all of them driving `_open`, none of them touching a network.
