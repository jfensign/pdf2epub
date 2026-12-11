# Parity + local-first LLM repair pass — design

Date: 2026-12-10 · Status: DRAFT (awaiting approval)
Peer compared against: github.com/overcuriousity/pdf2epub (marker-based, 1,078 LOC, no validation, no tests)

## Goal

Close every feature gap vs overcuriousity, then extend past them. Their advantages
that we lack: GPU breadth (CUDA/ROCm/MPS), preserved image filenames, LLM
postprocessing, first-class Markdown/metadata artifacts, one-shot directory batch,
interactive metadata entry, dependabot. "Then some": a repair pass that is
*safer and local-first*, sidecars that are gate-verified, and batch that is resume-safe.

Scope decisions (user direction m04299): full parity, except the LLM pass must
support **local backends** (llama-swap, Ollama, llama.cpp). Deliberate non-goals,
documented honestly in README rather than silently skipped:

- **No Windows/macOS-native support story and no `python -m` MPS container.**
  MPS cannot run in our Linux CUDA image; native-Mac installs would need
  Python 3.10–3.14 support and an untestable CI matrix. Parity here = a ROCm
  build profile + device auto-detect, so AMD servers work.
- **No interactive metadata prompts.** We are headless-first; parity is achieved
  with `--title/--author/--lang` flags instead.
- **No executing LLM-generated code.** overcuriousity asks an AI to write a
  per-document Python regex script and runs it (RCE surface, hardcoded paths,
  manual steps). We keep the model in a proposal channel: JSON edits applied
  deterministically, every edit logged, EPUBCheck gate still downstream.

## 1. LLM assist pass (`src/pdf2epub/llm_repair.py`) — the centerpiece

**Position.** `_postprocess` (pipeline.py:180), after `convert_math`, before
`split_chapters`. Runs on the postprocessed HTML string. The EPUBCheck gate
(`_gate`, pipeline.py:218) remains the backstop after packaging.

**Default off; opt-in via env.** New `Config.from_env` fields:

| Env var | Default | Meaning |
|---|---|---|
| `PDF2EPUB_LLM_BASE_URL` | `` (off) | OpenAI-compatible root, e.g. `http://127.0.0.1:8080/v1` |
| `PDF2EPUB_LLM_MODEL` | `default` | model name; llama-swap routes on this |
| `PDF2EPUB_LLM_API_KEY` | `` | sent as `Authorization: Bearer` only when set |
| `PDF2EPUB_LLM_TIMEOUT` | `120` | per-request seconds |
| `PDF2EPUB_LLM_MAX_EDITS` | `200` | global cap on applied replacements |

**Backends.** One client speaking OpenAI Chat Completions (`POST {base}/chat/completions`)
works unmodified against llama.cpp `llama-server` (`/v1`), Ollama (`http://host:11434/v1`),
llama-swap (routes by model name), and hosted OpenAI. Stdlib `urllib.request` only —
zero new dependencies.

**Contract.** System prompt: you are a conservative cleaner; fix only mechanical
artifacts (OCR confusables, ligatures, stray duplicated lines, mislabelled
furniture headings, malformed footnote links); every `find` MUST be a verbatim
substring of the supplied HTML; never touch tags/attributes unless the fix
requires it; reply JSON only: `{"edits":[{"find","replace","why"}]}`.

Request: one call with the full HTML if ≤ `LLM_CHUNK_CHARS` (default 48 000),
else split at chapter-ish boundaries. `temperature: 0`; first attempt sends
`response_format: {"type":"json_object"}`; on any parse/validation failure retry
once without it (local servers vary), then give up gracefully.

**Deterministic application (the safety design).**

- `find` must be a non-empty verbatim substring of the current text; skipped with
  reason otherwise. No regex, no scripts, no model-executed anything.
- Replacements applied in array order; total capped at `LLM_MAX_EDITS`.
- Any failure mode (timeout, HTTP error, bad JSON, zero usable edits) ⇒ **warn +
  skip the pass**; the conversion never dies because the LLM is sick (fail-open
  by design here, because the gate is the real quality contract).
- Audit trail: `workdir/llm-repair.json` — model, base_url (no key), per-edit
  why/applied/count, totals, latency.

**Tests.** Mock `urllib.request.urlopen`: happy edits applied; substring-guard
skips; MAX_EDITS cap; bad JSON → skip with warning; timeout → skip; API key header
present/absent; json_object retry path. No network in CI.

## 2. Preserved image filenames (`package.py`)

After pandoc, post-process the EPUB zip: any `media/file<N>.<ext>` entry is
renamed to its original staged filename (mapping derived from document-order
`src` references → staged names; pandoc ≥3.7 renames, 3.1 keeps — verified
locally both ways). HTML `href`s rewritten in the same pass; on any ambiguity
(collision, missing mapping) keep pandoc's name — fail-safe. Replaces the
relaxed assertion in `tests/test_package.py` (b302) with a strict one: the
original `plate-01.jpg` must appear in the namelist for *both* pandoc behaviors.

## 3. Markdown + metadata sidecars

`--emit-markdown` (flag) or `PDF2EPUB_EMIT_MD=1`: after publish, write
`<publish_stem>.md` and `<publish_stem>.metadata.json` next to the EPUB in the
library. MD = final chapter HTML → `pandoc -t gfm` (reuses the dependency; no
new export path). JSON = `{title, author, lang, profile, pages, sha256,
gate_status, llm_repair: {applied, skipped} | null}`. Resume-safe: sidecars
share the content-hash publish stem, never clobber a different book.

## 4. Batch mode + metadata overrides (`cli.py`)

- `pdf2epub convert <dir>` → all `*.pdf`, sorted, non-recursive. Per-file
  fail-soft: one bad book can't kill the batch; final summary line
  `N ok, M failed`; exit 1 iff M > 0. `--start-page/--max-pages` apply per file.
- `--title/--author/--lang` override `book_meta` fields end-to-end (package.py:54),
  including the EPUB `lang` (fixes the very wart we found in their code — theirs
  hardcodes `en` in the OPF). Precedence: flag > PDF `/Title`,`/Author` > stem.

## 5. GPU breadth (Dockerfile + docs, honest claims)

- `ARG TORCH_INDEX=https://download.pytorch.org/whl/cu126` replaces the hardcoded
  extra-index in the Dockerfile; `TORCH_INDEX=` (empty) ⇒ plain PyPI; rocm builds
  pass `--build-arg TORCH_INDEX=https://download.pytorch.org/whl/rocm6.2`.
- README: ROCm compose example (`device_requests` + correct index) and a
  "GPU & platform support" section: CUDA = tested flagship; ROCm = build profile,
  community-tested; MPS/Windows = out of scope, with the why.
- Device auto-detect helper (`cuda` → `mps` → `cpu`) used by the extract worker
  when docling's accelerator options are set from config — unit-testable on host
  without any GPU.

## 6. Dependabot

`.github/dependabot.yml`: weekly `github-actions` + `pip` (root). Free.

## 1b. Amendment: vision layout pass (user directive, 2026-12-11)

"The LLM should also be used to fix the layout (it is allowed to do some
visual checks too)." Same containment model as §1: the model never runs code
and never rewrites the document wholesale — proposals are verbatim-substring
`{find,replace}` edits applied deterministically by us.

- **Where:** `_postprocess`, after the text repair pass, before `split_chapters`.
  Runs only if `cfg.llm_base_url` is set **and** `PDF2EPUB_LLM_LAYOUT=1`.
- **Page mapping:** docling emits `data-page` divs
  (`postprocess.py` `_page_elements`, :400); reuse it to slice the final HTML
  into per-page fragments.
- **Images:** render page *i* with PyMuPDF (`fitz.open(str(src_pdf))[i-1]`,
  `get_pixmap(matrix=fitz.Matrix(s,s))`, `s` sized so max edge ≤1024px), JPEG
  bytes. `import fitz` inside the function (extract extra only);
  `ImportError` → warn + skip the whole layout pass.
- **Vision request:** OpenAI content-parts message
  `[{"type":"text",...},{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,..."}}]`;
  model = `cfg.llm_vision_model` (empty ⇒ reuse `cfg.llm_model`).
  Env: `PDF2EPUB_LLM_VISION_MODEL`, `PDF2EPUB_LLM_LAYOUT_MAX_PAGES=12`;
  budget ≤2 vision calls/page (propose + verify).
- **Page selection under cap:** classifier-flagged pages first (tables /
  multi-column from the profile), then ascending page order; pages beyond the
  cap are skipped and listed in the report.
- **Verify loop:** after applying a page's edits, one second vision call (same
  image + edited fragment); regressions are flagged in the report only — never
  auto-rolled-back; EPUBCheck remains the hard gate.
- **Report:** `llm-repair.json` gains `layout: [{page, issues, applied,
  skipped, verified}]`.
- **Config:** `llm_layout: bool = False`, `llm_vision_model: str = ""`
  (empty ⇒ `llm_model`), `llm_layout_max_pages: int = 12`.

## Rollout

Branch `feat/parity-and-llm-repair` from `9054864`; one PR; existing CI jobs
unchanged (all new tests host-mockable). Order: (1) dependabot + batch +
overrides + sidecars (low risk), (2) filename preservation, (3) GPU profile,
(4) LLM pass last — it is the only piece with an external dependency shape.
