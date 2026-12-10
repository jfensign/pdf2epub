# pdf2epub — Watch-Folder PDF → Reflowable EPUB 3 Converter

Date: 2026-12-09
Status: draft v2 (builder-check incorporated; pending user approval)
Owner: joseph + agent

## 1. Intent and why

Joseph reads on e-readers from 3.4″ e-ink (Kobo-class) to 10.3″ tablets. His PDF
backlog (and future trickle) mixes three kinds of document: scanned books (image-
only pages), two-column documents (papers, some with math/figures/tables), and
simple text-based PDFs. Converting them today is manual and hit-or-miss; most
tools either choke on scans/columns or produce an EPUB that "looks like a
converted PDF" — hard line-break artifacts, headers injected mid-paragraph,
figures dumped out of order.

He wants a converter that **identifies the PDF type itself** and routes each
file to the right treatment, so that any PDF dropped into a folder comes back
out as a genuine reflowable EPUB 3: font size, margins, hyphenation, and
dark/light mode all controlled live by the device, and the same file reading
well on 3.4″ and 10.3″ alike.

Delivery shape (his call): a **watch-folder service** in this homelab's
docker-compose stack — drop PDFs into `inbox/`, EPUBs appear in `library/`.
Transferring EPUBs to devices is out of scope. A one-shot CLI comes free as the
same entrypoint.

## 2. Goals

- G1 — Auto-classify every incoming PDF (scan / two-column-or-complex /
  simple-text) and route accordingly, with the chosen route recorded in the
  per-file report. No manual mode selection.
- G2 — Reflowable EPUB 3 output that is readable at 3.4″ with the device's own
  font controls: correct reading order, no mid-word line-wrap artifacts,
  headers/footers/page-numbers stripped from body flow, correct `xml:lang`
  (enables device hyphenation on Kobo/PocketBook), semantic chapter structure
  (real `h1`/`h2`, page-break per chapter), fluid type via minimal reader CSS.
- G3 — Scans are genuinely OCR'd into reflowable text (not page images).
- G4 — Figures and tables survive: figures recompressed/resized to keep EPUBs
  e-reader-friendly; genuine tables become HTML tables where structure is
  recovered, otherwise per-table cropped image fallbacks placed in reading
  order.
- G5 — Validation gate: every output passes EPUBCheck with 0 errors before it
  is written to `library/`.
- G6 — Resilience: queue survives container restart; per-file failures land in
  `quarantine/` with a report explaining why, never silent loss.
- G7 — Reasonable cost model on the shared RTX 5090: simple text PDFs
  (majority) skip the heavy GPU layout stage and convert in seconds–minutes;
  heavy path reserved for what needs it.

## 3. Non-goals

- Device sync / Calibre or Komga integration.
- DRM removal or encrypted PDFs (quarantine with clear report).
- Fixed-layout EPUB (children's books etc.) — reflowable only.
- Visual fidelity to the PDF page (explicitly sacrificed; original PDF is kept).
- Web UI (may come later; the queue's SQLite state is its future backend).
- Simultaneous multi-GPU throughput tuning; one worker is enough.

## 4. Anti-goals

- A "conversion" that silently produces garbage: every output and every
  failure must carry a quality report (see §8).
- Output that preserves PDF page-ness: line breaks, page numbers, running
  headers in body text are defects, not features.
- Multi-hundred-MB EPUBs from uncompressed screenshots/figures.
- A pipeline that only works on the golden corpus — scans must be degraded
  gracefully, not crash.

## 5. Constraints

- Runs on this host: RTX 5090 32 GB (shared with comfyui/llama-swap), Docker +
  compose, existing `ai-net` network and repo conventions (bind mounts under
  the repo dir, `HOST_UID/HOST_GID` pattern, pinned local images — see
  `docker-compose.yml` for the house style).
- Self-hosted, no external text APIs. Open-source stack only, permissive
  preferred: Docling (Apache-2.0), OCRmyPDF (MPL-2.0), Tesseract (Apache-2.0),
  pandoc (GPL-2.0+, CLI use), EPUBCheck (BSD), Python watcher.
- MinerU (AGPL-3.0) acceptable as an optional fallback engine (personal use,
  no redistribution), but not on the critical path.
- GPU coexistence: the worker must not hold VRAM when idle (load model,
  convert, release) so comfyui keeps working. Joseph approved a ~2–4 GB
  VRAM spike per conversion overlapping comfyui; idle-release hygiene
  (§7.8) is the agreed safeguard.
- Dev loop (Joseph approved): host Python venv + headless JRE for fast unit
  tests and EPUBCheck; container builds reserved for final end-to-end.
  Host internet is fine for the one-time multi-GB weight/pip downloads.

## 6. Approaches considered

- **A. Docling core + smart router** — cheap CPU classifier routes to light /
  layout / OCR paths; Docling (CUDA) provides layout, reading order, table
  structure, figure extraction → HTML → pandoc → EPUB 3 → EPUBCheck.
  Pros: Apache-2.0, strong structured export, proven prior art
  (github.com/daikeren/pdf-to-epub: Docling → HTML → pandoc → EPUB3,
  EPUBCheck-clean on a 1,326-page Chinese book). Cons: raw OCR on bad scans is
  good, not best.
- **B. MinerU core** — best raw robustness on nasty scans/CJK/math; markdown →
  pandoc. Cons: heavier, slower, AGPL-3.0, we'd build the EPUB spine
  ourselves; less proven as an *EPUB* pipeline.
- **C. OCRmyPDF pre-pass + Docling** — scans get deskew/denoise/OCR into a
  clean text layer, then flow through the text route. Cons alone: an extra
  stage to maintain.

**Chosen: A with C wired in as the scan route from day one** (Joseph approved).
OCRmyPDF fixes exactly the input class where any layout model chokes. MinerU
stays a planned A/B fallback if real books convert poorly (§11).

## 7. Architecture (one container)

```
inbox/*.pdf ──watch──▶ queue (SQLite) ──▶ router ──▶ extraction ──▶ postprocess
                                                              │
library/*.epub + *.report.md ◀──EPUBCheck gate◀── pandoc ◀────┘
quarantine/*.pdf + *.report.md ◀── failure path
```

### 7.1 Watcher
- Python 3.12, `watchdog` (inotify) over `inbox/`; ignore dotfiles and partial
  writes — a job enqueues only after the file size is stable for a configurable
  settle window (default 5 s) and no `.part` sibling exists.
- Startup scan: everything already in `inbox/` is enqueued (crash recovery
  uses the same path). SQLite queue states: `pending → running → done |
  failed(retry_count)`; on startup, `running` jobs revert to `pending` with
  retry (max 2 attempts).

### 7.2 Classifier (CPU, pypdf + pdfplumber word x-positions, <1 s/doc)
Sample up to 12 evenly-spaced pages; compute: extracted-text density
(chars/page), raster coverage (image bytes vs. text area), and a column score
(bimodality of word-start x-positions). Routing thresholds are
config/env-tunable; starting points:
- density < ~50 chars/page on the median sampled page → **scan route**
- else column score or mixed content (figures/tables detected) → **layout route**
- else → **text route**
Classification decision + raw metrics always go into the report. A
`PDF2EPUB_FORCE_ROUTE` env/CLI flag overrides.

Routing and language are orthogonal: language (script-share of extracted
chars) is detected per document and drives Tesseract language list, CJK
post-processing rules, and `xml:lang`. A Chinese scan therefore routes scan
with `chi_sim(+eng)` OCR; no separate "Chinese" route exists.

### 7.3 Extraction routes
- **text** — Docling with layout model **off** (`do_ocr=False`,
  `do_table_structure=False` unless tables probed present): fast, no GPU
  needed.
- **layout** — Docling on CUDA: layout + reading order + table structure +
  figure export, `do_ocr=False` (text layer trusted).
- **scan** — OCRmyPDF pre-pass: `--oversample 2.0` (premium: deskew, unpaper
  cleanup), Tesseract with auto-detected languages
  (`pdf2zh`-style lang list configurable; default `eng+chi_sim`), JPEG
  quality/size reduction so OCR'd PDFs don't explode; then re-classify →
  normally text or layout route with `do_ocr=False`. If OCR yields < ~100
  chars/page, do **not** emit an image-only EPUB: quarantine with report.

All routes converge on a Docling-HTML + extracted-images intermediate.

### 7.4 Post-processing (BeautifulSoup; this is where "perfect" is won)
- Repair PDF line-wrap artifacts: join broken lines within paragraphs; remove
  intra-word hyphenation at joins; collapse whitespace runs — with CJK-aware
  rules (no space re-insertion between CJK chars; strip end-of-line spaces
  inside CJK text).
- Drop running headers/footers/page numbers: repeated line patterns across
  page top/bottom zones (Docling page areas + text repetition heuristic).
- Images: convert figures to JPEG (default q=88), cap long edge (default
  1600 px), keep original for tables needing fidelity as lossless PNG crops;
  every `<img>` gets `alt` from caption when available.
- Tables: Docled table → HTML table; unrecovered table structure → image
  fallback in reading order.
- Structure: map Docling section headings → `h1`–`h3` (two-column papers:
  body prose maps to `<p>` — no fabricated heading hierarchy; TOC from real
  headings only); split any chapter
  section > ~120 KB HTML into subsection files (small e-ink memory); set
  document `lang` from classifier (zh-CN / en / …).

### 7.5 Packaging (pandoc CLI)
- Postprocessed HTML → `pandoc --to epub3`: `--epub-chapters-level`-appropriate
  TOC, metadata (title/author from PDF metadata, fallback to filename),
  `--css reader.css`, cover = first figure > threshold or title page if found.
- `reader.css` (my call, minimal — the device should own typography): fluid
  root size via `rem` only, `hyphens: auto`, `img { max-width: 100%; height:
  auto; }`, `page-break-inside: avoid` for figures/tables, footnote styling,
  `@page { margin: 0 }` so device margins win. No embedded fonts, no fixed
  px sizes.

### 7.6 Validation gate
- EPUBCheck 5.x via bundled JRE. 0 errors → publish to `library/<title>.epub`.
  Errors → retry once (route escalation, §7.7), then quarantine with report.

### 7.7 Failure handling
- Attempt 1 as routed. Attempt 2 escalates: text→layout, layout→layout with
  `force_full_ocr` on, scan→scan with higher oversample (3.0) + different
  preprocessing preset. Then quarantine. Queue never blocks; per-file failure
  isolation.

### 7.8 GPU hygiene
- Heavy extraction runs in a short-lived child process per job (or subprocess
  pool that exits after N idle minutes) so CUDA context and model weights are
  freed between jobs; simple text route avoids CUDA entirely.

## 8. Per-file report (sidecar `<name>.report.md` + `.report.json`)
Route chosen + classifier metrics, pages/words in and out, OCR language(s) and
low-confidence warnings, figure/table counts (kept vs. fallback), EPUBCheck
result, timings, failures with the exact error. This is also the corpus
evaluation artifact (§11).

## 9. Layout on disk / in compose

- Repo root: `Dockerfile`, `src/`, `reader.css`, `tests/`.
- Runtime dirs bind-mounted: `inbox/`, `library/`,
  `pdf2epub/quarantine/`, `pdf2epub/work/` (scratch, disposable).
- Named volume for model weights (`HF_HOME`/Docling artifacts) + apt caches →
  fast restarts; first start downloads weights.
- Compose service `pdf2epub`: build local image — base
  `nvidia/cuda:12.6.3-runtime-ubuntu24.04` (torch cu12x wheels via pinned
  pip; EPUBCheck runs on a headless JRE inside the container, so the gate has
  zero host dependencies),
  `restart: unless-stopped`, GPU reservation (`driver: nvidia`),
  `HOST_UID/HOST_GID` convention.
- CLI: `docker compose exec pdf2epub pdf2epub convert in.pdf -o out.epub`
  (same core as the watcher path, bypasses queue).
- Inbox delivery is OS-level and unconstrained (scp/rsync/Samba/`mv`) — the
  service only sees the mounted directory; no upload endpoint is built.

## 10. Acceptance corpus & criteria

Seed corpus (Joseph provides 2–5 of his own PDFs, including his worst scan,
in `pdf2epub/tests/corpus/` — confirmed): representative coverage of
1. text-based novel/report; 2. two-column paper with math + figures + ≥1
table; 3. real degraded scan; 4. Chinese PDF; 5. a long book for size stress
(as few files as cover the classes). Deterministic unit-test fixtures may be
synthesized by the builder.

Definition of done per file: EPUBCheck 0 errors; opens and paginates on
Calibre's reader / Kobo emulator; body text has no end-of-line artifacts on
inspection (grep extracted XHTML for suspicious single-newline-in-sentence
rate); figures present and in order; fonts resizable at 3.4″-equivalent
viewport with no horizontal scroll; EPUB size < 150 MB. Route correctness
checked against corpus labels.

## 11. Ruled as "leave to the builder"
Classifier threshold tuning against real corpus; exact Docling
pipeline options per route; postprocessor rule ordering; report format
details; CI-less homelab dev loop (pytest for router/postprocessor with
golden fixtures; end-to-end smoke on corpus is manual/agent-driven); whether
to add MinerU fallback later (trigger: ≥2 corpus files judged poor after
route escalation).

## 12. Risks
- Docling OCR-less route on PDFs with a *bad* text layer (garbled fonts):
  mitigated by classifier confidence + `force_full_ocr` escalation.
- Math-heavy papers: equations export as inline figure images — Joseph
  explicitly accepted this; LaTeX reflow is out of scope v1 (revisit via
  MinerU only if images prove unreadable on device).
- Very large scans inflate OCR'd intermediate PDFs — OCRmyPDF output size caps
  configured; work/ on a scratch mount.
- Weight downloads on first start are multi-GB — host internet confirmed
  adequate; offline priming via the existing `hf-downloader` service remains
  documented as a fallback.
