# pdf2epub

Local service that watches a folder for PDFs and converts each one into a
reflowable, reader-friendly **EPUB3**. No network service, no uploads: the
conversion runs on your own CPU/GPU with docling, and every book is checked
with [EPUBCheck](https://github.com/w3c/epubcheck) before it reaches the
library folder.

The gate validates; it does not promise. A passing report means EPUBCheck
found no errors — the checks a reader actually makes (fonts, reflow, image
support) are broader than what EPUBCheck can see.

## Quick start (docker compose)

The service ships in this repo's `docker-compose.yml`:

```bash
docker compose build pdf2epub   # first build pulls torch cu126 + deps (slow)
docker compose up -d pdf2epub   # first start downloads docling/EasyOCR models
```

Then **drop any PDF into `inbox/`**. Within minutes (a 300-page book
takes ~10–30 on CPU) you get in `pdf2epub/library/`:

- `<slug>-<digest>.epub` — the converted book
- `<slug>-<digest>.report.md` / `.report.json` — the conversion report

Failures land in `pdf2epub/quarantine/` with the same report pair, so a bad
PDF never blocks the queue. The drop in `inbox/` stays there — quarantine
holds a copy, so nothing is lost either way. Models are cached in the
`pdf2epub-models` volume.

EPUBCheck ships inside the image: `docker compose build` downloads it, installs
it under `/opt/epubcheck` (root-owned, mode 755 — the gate only reads it), and fails the build if `java -jar
/opt/epubcheck/epubcheck.jar --version` does not answer. So on a normal image
the gate always runs. Only your own edits to the image, or
`PDF2EPUB_GATE_ENABLED=false`, can stop it, and the report then says so instead
of looking clean: `Gate: unavailable (<reason>)` when the jar cannot run, `Gate:
skipped (disabled via PDF2EPUB_GATE_ENABLED)` when you switched the gate off.
Publishing continues in both cases — the book arrives unvalidated, with the
reason in its report.

If you built this image **before** it started running as a non-root user, the
existing `pdf2epub-models` volume is root-owned and docling cannot write its
download locks. One-time fix: `docker compose stop pdf2epub && docker volume
rm pdf2epub-models`, then `docker compose up -d pdf2epub` (models re-download
once). Volumes created by the current image need nothing.

Two housekeeping notes:

- `pdf2epub/work/` accumulates one scratch directory per conversion (images,
  OCR output, the assembly tree). It is never pruned automatically — delete
  anything in it freely once the report for that book exists.
- The service runs in the foreground, so one-shot commands work alongside it:
  `docker compose exec pdf2epub pdf2epub convert /inbox/some.pdf` (paths are
  inside the container: `inbox/` is mounted at `/inbox`).

## GPU & platform support

The image installs torch from the PyTorch wheel index chosen by the
`TORCH_INDEX` build arg (default `cu126`):

- **CUDA (NVIDIA)** — the flagship profile, the only one CI tests. The
  default image ships torch cu126, so the quick start above is all it takes.
- **ROCm (AMD)** — a build profile, untested in CI. One command:

  ```bash
  docker build --build-arg TORCH_INDEX=https://download.pytorch.org/whl/rocm6.2 -t pdf2epub:rocm .
  ```

  ROCm torch builds expose CUDA, so device auto-detection needs no change.
  Map the AMD devices in `docker-compose.yml` (compose translates `devices:`
  into the API's `device_requests`):

  ```yaml
  services:
    pdf2epub:
      image: pdf2epub:rocm
      devices:
        - /dev/kfd:/dev/kfd
        - /dev/dri:/dev/dri
  ```

  An empty value (`--build-arg TORCH_INDEX=`) installs plain PyPI torch
  (CPU-only wheels).
- **Apple Silicon (MPS)** — host-only: `pip install ".[extract]"` on macOS.
  `resolve_device` auto-detects MPS after CUDA; the Linux container image
  has no MPS runtime, so this path never runs inside Docker.
- **Windows** — unsupported. Docker Desktop on WSL2 is the documented path
  (CUDA works through the WSL2 drivers).

Why only CUDA is flagship: CI can only test CUDA on this host. The ROCm,
MPS, and Windows paths ship on trust — the code detects them, but only
NVIDIA is continuously verified.

## How conversion works

Each PDF is classified, then routed by how much layout work it needs:

1. **text** — born-digital PDFs with a text layer: direct extraction.
2. **layout** — two-column books, tables, headings worth preserving: docling's
   full layout model.
3. **scan** — no usable text layer: OCR first (tesseract, `eng` + `chi_sim`
   by default), then extraction.

Escalation is automatic: if a route's output fails the epubcheck gate or looks
empty, the pipeline retries one level up. Set `PDF2EPUB_FORCE_ROUTE` (in
`docker-compose.yml` environment) to `text`, `layout`, or `scan` to pin a
route, instead of trusting the classifier (see §2 of the design doc).

## LLM assist (local-first)

An optional cleanup pass can ask a local model for help with the mess a
converter leaves behind: headings that never became `<h2>`, running headers
surviving as body text, a paragraph glued to a page number. It is off by
default — with no endpoint configured nothing is sent anywhere, and a conversion
is identical to the ones above.

The pass is **conservative by construction**. The model writes no code and
touches no files: it may only answer with JSON edits of the shape
`{"op": "replace", "old": "...", "new": "..."}`, and every edit is checked
before it lands — `old` must appear exactly once in the HTML, and `new` must
parse and must not introduce an element the spine schema forbids. Anything else
is counted as `skipped`. A pass that cannot reach the model hands back the HTML
as it found it, so a sick server costs you the polish and nothing else; the
epubcheck gate remains the real quality contract.

Point it at anything that serves OpenAI-compatible `/v1/chat/completions`:

```bash
# llama.cpp server
PDF2EPUB_LLM_BASE_URL=http://127.0.0.1:8080/v1
PDF2EPUB_LLM_MODEL=qwen2.5-7b-instruct

# Ollama
PDF2EPUB_LLM_BASE_URL=http://host.docker.internal:11434/v1
PDF2EPUB_LLM_MODEL=qwen2.5:7b

# llama-swap — a route name is just a model name here
PDF2EPUB_LLM_BASE_URL=http://llama-swap:8080/v1
PDF2EPUB_LLM_MODEL=qwen-7b-for-headings

# OpenAI, if you must — there are plenty of local options now
PDF2EPUB_LLM_BASE_URL=https://api.openai.com/v1
PDF2EPUB_LLM_API_KEY=sk-...
```

The key travels in a request header and nowhere else: not in a report, a sidecar,
or a log line. The knobs are `PDF2EPUB_LLM_MAX_EDITS` (200 — this is a polish
pass, not a rewrite), `PDF2EPUB_LLM_CHUNK_CHARS` (48000) and
`PDF2EPUB_LLM_TIMEOUT` (120).

**Vision layout** is a second, separate opt-in for the pages the text pass cannot
help with, where a two-column scan or a table lost its shape. Each page is
rendered to an image — that needs `PyMuPDF` (`pip install pymupdf`; it is in the
`dev` extra but not yet in the worker image, and without it the pass logs one
warning, reports no layout pages, and leaves the book alone) — and asked twice:
once for edits, then once about the result.

```bash
PDF2EPUB_LLM_LAYOUT=1
PDF2EPUB_LLM_VISION_MODEL=qwen2.5vl:7b    # falls back to PDF2EPUB_LLM_MODEL
PDF2EPUB_LLM_LAYOUT_MAX_PAGES=12          # the vision budget
```

The second call exists for you, not for the pipeline: its issues are logged and
reported, but an edited page is never reverted, because "fix the fix" loops are
where agents burn their budgets. This half ships documented and **untested
against real models** — the tests drive it with a fake endpoint — so treat
`PDF2EPUB_LLM_LAYOUT=1` as experimental and read what comes back.

When either pass runs it writes `<workdir>/build1/llm-repair.json` and its
summary rides along in the metadata sidecar as `llm_repair`.

## Reading a report

- **Classification** — detected language, text coverage, chosen route.
- **Attempts** — every extraction attempt, its route, duration, and outcome.
- **Gate** — epubcheck `errors` (any error quarantines the book) and `warnings`;
  `status` is `ok`, `failed`, `unavailable` (jar could not run — see `reason`) or
  `skipped` (gate disabled).
- **llm_repair** — `null` unless the LLM pass ran (see *LLM assist*); then the
  model and endpoint called, the edits applied and skipped, and one entry per
  vision page with its applied count, whether the verify call answered, its issues.
- **Outcome** — `published` path or `quarantine` path plus `error`, and total
  wall time. `"gate": {"status": "ok", "ok": true, "errors": 0}` in the JSON is
  the pass mark.

## Host development

```bash
cd pdf2epub
python3 -m venv .venv && .venv/bin/pip install -e ".[dev,extract]"
.venv/bin/python -m pytest -q -k "not integration"   # host suite
```

The container end-to-end test is the one marked `integration`; it skips
unless you point it at a real book:

```bash
PDF2EPUB_E2E_PDF=tests/corpus/<book>.pdf \
    .venv/bin/python -m pytest tests/test_e2e_container.py -q -x -s
```

## Corpus

`tests/corpus/` (gitignored) holds the books we test against. If you add a
book there, run the E2E command above once and commit nothing — the point of
the corpus is to catch regressions before they reach the library folder.
