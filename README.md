# pdf2epub

Local service that watches a folder for PDFs and converts each one into a
reflowable, reader-friendly **EPUB3**. No network service, no uploads: the
conversion runs on your own CPU/GPU with docling, and an epubcheck gate
guarantees the output opens in any EPUB reader.

## Quick start (docker compose)

The service ships in this repo's `docker-compose.yml` as `pdf2epub`:

```bash
docker compose build pdf2epub   # first build pulls torch cu126 + deps (slow)
docker compose up -d pdf2epub   # first start downloads docling/EasyOCR models
```

Then **drop any PDF into `pdf2epub/inbox/`**. Within minutes (a 300-page book
takes ~10–30 on CPU) you get in `pdf2epub/library/`:

- `<slug>-<digest>.epub` — the converted book
- `<slug>-<digest>.report.md` / `.report.json` — the conversion report

Failures land in `pdf2epub/quarantine/` with the same report pair, so a bad
PDF never blocks the queue. Models are cached in the `pdf2epub-models` volume.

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
route and skip classification when you already know what the book is.

## Reading a report

- **Classification** — detected language, text coverage, chosen route.
- **Attempts** — every extraction attempt, its route, duration, and outcome.
- **Gate** — epubcheck `errors` (must be 0 to publish) and `warnings`.
- **Outcome** — `published` path or `quarantine` path plus `error`, and total
  wall time. `"gate": {"ok": true, "errors": 0}` in the JSON is the pass mark.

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
