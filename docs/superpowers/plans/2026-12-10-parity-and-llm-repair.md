# Parity + local-first LLM repair — implementation plan

> **REQUIRED SUB-SKILL:** Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans before implementing.

**Goal:** implement every approved parity feature from `docs/superpowers/specs/2026-12-10-parity-and-llm-repair-design.md` (design approved m04319): dependabot, GPU breadth, metadata overrides, batch mode, sidecars, preserved image filenames, local-first LLM repair pass.
**Architecture:** env-driven `Config.from_env` (config.py) is the only channel into `pipeline.convert_file`; the LLM pass is a pure `str -> str` stage inside `_postprocess` whose output is still gated by EPUBCheck. No new Python dependencies (stdlib `urllib.request`); pandoc stays the only packaging binary.
**Tech Stack:** Python ≥3.12, pandoc 3.x, docling (extract extra), GitHub Actions, Docker `ARG TORCH_INDEX`.
**Branch:** `feat/parity-and-llm-repair` from `9054864`. One PR. Test command everywhere: `cd ~/pdf2epub && python -m pytest tests/<file> -q` (host python has no docling; keep new tests host-runnable — mock `urllib.request.urlopen`, never hit network).

**Global constraints:** core import must stay dependency-free (`import pdf2epub.config` works without torch/docling); `convert_file` never raises; every LLM failure mode degrades to warn+skip; watch-service behavior unchanged when no new env vars are set; Conventional Commits.

**Review focus (inputs the design must not silently mishandle):**
1. Adversarial/malformed LLM replies — code fences, prose around JSON, non-substring `find`, edit counts beyond cap.
2. EPUB zip edge cases in the media rename — no media dir, name collisions, stored `mimetype` entry must stay first + uncompressed.
3. Batch directory: empty dir, no `*.pdf`, mixed good+bad files, `-o` with a directory.
4. Override propagation: `--lang` must reach the OPF `lang` and `xml:lang`, watch mode must keep `None` defaults.
5. pandoc version drift: media naming (3.1 keeps, ≥3.7 renames to `media/fileN.ext`) and `-t gfm` failure must never fail a conversion.

---

### Task 1 — Dependabot

**Files:** Create `.github/dependabot.yml`
**Consumes:** nothing. **Produces:** nothing imported.

- [ ] Create `.github/dependabot.yml`:
  ```yaml
  version: 2
  updates:
    - package-ecosystem: github-actions
      directory: /
      schedule: { interval: weekly }
    - package-ecosystem: pip
      directory: /
      schedule: { interval: weekly }
  ```
- [ ] Commit: `chore(ci): add dependabot for actions and pip`

### Task 2 — GPU breadth (ROCm build profile + MPS detection)

**Files:** Modify `src/pdf2epub/worker.py:33-42`, `tests/test_extract.py`, `Dockerfile:18-22`, `README.md`.
**Consumes:** `Config.device` (default `"auto"`). **Produces:** `resolve_device(requested: str | None) -> str` now returning `"cuda" | "mps" | "cpu"`; Dockerfile build arg `TORCH_INDEX`.

- [ ] Failing test in `tests/test_extract.py` (extend the pattern at :290):
  ```python
  def test_resolve_device_prefers_cuda_then_mps(monkeypatch):
      import types, sys
      fake = types.ModuleType("torch")
      fake.cuda = types.SimpleNamespace(is_available=lambda: False)
      fake.backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: True))
      monkeypatch.setitem(sys.modules, "torch", fake)
      assert worker.resolve_device("auto") == "mps"
  ```
  Run: `python -m pytest tests/test_extract.py -q` → FAIL.
- [ ] In `worker.py:42` replace the return with:
  ```python
  if torch.cuda.is_available():
      return "cuda"
  if getattr(getattr(torch, "backends", None), "mps", None) is not None and torch.backends.mps.is_available():
      return "mps"
  return "cpu"
  ```
  Run → PASS. Commit: `feat(extract): auto-detect Apple MPS after CUDA`.
- [ ] Dockerfile: replace the hardcoded extra-index (line 22) with:
  ```dockerfile
  ARG TORCH_INDEX=https://download.pytorch.org/whl/cu126
  RUN if [ -n "$TORCH_INDEX" ]; then \
        pip install --extra-index-url "$TORCH_INDEX" ".[extract]"; \
      else \
        pip install ".[extract]"; \
      fi
  ```
  (the `ARG` goes before the `RUN`, after the COPY of project files; keep every other layer unchanged). Verify the CUDA default still builds: `docker build -t pdf2epub:torchidx .` (this is the flagship image — must succeed on this host).
- [ ] README: add **"GPU & platform support"** section — CUDA = tested flagship; ROCm = build profile, one command:
  `docker build --build-arg TORCH_INDEX=https://download.pytorch.org/whl/rocm6.2 -t pdf2epub:rocm .` + compose `device_requests` snippet; MPS = host-only (macOS, `pip install ".[extract]"`), Windows = unsupported; state *why* (CI cannot test them). Commit: `feat(docker): TORCH_INDEX build arg + honest platform support docs`.

### Task 3 — Metadata overrides (`--title/--author/--lang`)

**Files:** Modify `src/pdf2epub/config.py` (Config + from_env), `src/pdf2epub/package.py:54-61` (`book_meta`), `src/pdf2epub/pipeline.py` (`_postprocess` meta call site ~:214), `src/pdf2epub/cli.py` (convert parser + `_convert`), `tests/test_config.py`, `tests/test_package.py`.
**Consumes:** CLI flags. **Produces:** `Config` fields `title_override: str | None`, `author_override: str | None`, `lang_override: str | None` (all default `None`); `book_meta(src_pdf: Path, profile: DocProfile, cfg: Config | None = None) -> BookMeta` — precedence **flag > PDF `/Title`,`/Author` > stem** (design §4).

- [ ] Failing tests:
  - `tests/test_config.py`: `Config.from_env({})` ⇒ the three fields are `None`; from_env reads no env vars for these (overrides are CLI-only — assert they stay `None` even with random env noise).
  - `tests/test_package.py`: `book_meta(scan_pdf, profile, cfg=replace(Config(...), title_override="Override", author_override="A. Author", lang_override="de"))` ⇒ `meta.title == "Override"`, `meta.author == "A. Author"`, `meta.lang == "de"`; without cfg ⇒ unchanged legacy behavior (existing tests must still pass untouched).
  Run → FAIL.
- [ ] Implement: dataclass fields (no from_env keys); `book_meta` gains `cfg` param applying overrides last; `_postprocess` calls `book_meta(meta_src, profile, cfg)`. Run all three test files → PASS.
- [ ] CLI: add to the `convert` parser (before the `serve` parser):
  ```python
  convert.add_argument("--title", default=None, help="override the book title")
  convert.add_argument("--author", default=None, help="override the author")
  convert.add_argument("--lang", default=None, help="override the EPUB language tag (e.g. en, zh)")
  ```
  In `_convert`, first line: `cfg = dataclasses.replace(cfg, title_override=args.title, author_override=args.author, lang_override=args.lang)` (import `dataclasses`). `--lang` reaches OPF via `build_epub`'s existing `--metadata lang=` (`package.py` command list) and `xml:lang` (pandoc derives it from the same tag) — add a `tests/test_package.py` build_epub integration assertion: with `lang_override="de"` the packed `content.opf` contains `xml:lang="de"` (integration marker; skipped when pandoc missing).
- [ ] Run full `python -m pytest tests/ -q` → PASS. Commit: `feat(cli): --title/--author/--lang metadata overrides`.

### Task 4 — Batch mode (`convert <dir>`)

**Files:** Modify `src/pdf2epub/cli.py` (`_convert`, parser help), `tests/test_cli.py`.
**Consumes:** `convert_file(src, cfg, page_range=...) -> ConvertResult` (pipeline.py:332, never raises). **Produces:** `_convert` handling a directory source; returns `1` iff ≥1 file failed, `2` on bad invocation.

- [ ] Failing tests in `tests/test_cli.py` (monkeypatch `pdf2epub.cli.convert_file`, pattern already used there):
  ```python
  def test_convert_directory_is_failsoft(tmp_path, monkeypatch, capsys):
      for n in ("b.pdf", "a.pdf", "notes.txt"):
          (tmp_path / n).write_bytes(b"%PDF-1.4 fake")
      calls = []
      def fake(src, cfg, page_range=None):
          calls.append(src.name)
          return ConvertResult(ok=src.name != "b.pdf", epub=None, reports=[], quarantine=None)
      monkeypatch.setattr(cli, "convert_file", fake)
      rc = cli.main(["convert", str(tmp_path)])
      assert rc == 1                       # b.pdf failed
      assert calls == ["a.pdf", "b.pdf"]   # sorted, non-recursive, .txt ignored
      assert "1 ok, 1 failed" in capsys.readouterr().out
  def test_convert_directory_rejects_out(tmp_path):
      assert cli.main(["convert", str(tmp_path), "-o", "/tmp/x.epub"]) == 2
  def test_convert_empty_directory(tmp_path, capsys):
      assert cli.main(["convert", str(tmp_path)]) == 2  # nothing to do
  ```
  Run → FAIL.
- [ ] Implement in `_convert` before the single-file path: `p = Path(src)`; if `p.is_dir()`: `-o` ⇒ print error to stderr, return 2; `pdfs = sorted(p.glob("*.pdf"))`; empty ⇒ stderr + 2; loop `convert_file(pdf, cfg, page_range=page_range)` (same page window per file), print `f"{pdf.name}: {'ok' if r.ok else 'FAILED'}"` per file plus final `f"{ok} ok, {failed} failed"`; return 1 if failed else 0. Update the `convert` parser help: `src` help becomes `"path to a PDF, or a directory of PDFs (batch)"`. Full suite → PASS. Commit: `feat(cli): batch conversion for directories, fail-soft`.

### Task 5 — Markdown + metadata sidecars

**Files:** Create `src/pdf2epub/sidecars.py`; modify `src/pdf2epub/config.py`, `src/pdf2epub/pipeline.py` (`_postprocess` ~:180-216, `_Outcome` :138-147, publish block :400-413), `tests/test_sidecars.py` (new).
**Consumes:** `_Outcome` (gains `meta: BookMeta`, `markdown: Path | None`), `GateReport`, `publish_name`/`sha256_of` (pipeline.py:100,112). **Produces:**
```python
# sidecars.py
def write_sidecars(*, library: Path, stem: str, meta: BookMeta, profile: DocProfile,
                   gate: GateReport | None, epub: Path,
                   markdown_src: Path | None, llm: dict | None) -> list[Path]
def html_to_markdown(html_path: Path, out_md: Path) -> None  # pandoc -f html -t gfm; raises PackageError-like
```
Env: `PDF2EPUB_EMIT_MD=1` ⇒ `Config.emit_markdown: bool = False`.

- [ ] Failing `tests/test_sidecars.py`:
  ```python
  def test_write_sidecars(tmp_path):
      epub = tmp_path / "book-abcd.epub"; epub.write_bytes(b"EPUB")
      md = tmp_path / "book.md"; md.write_text("# Ch\n\ntext\n", encoding="utf-8")
      paths = write_sidecars(library=tmp_path, stem="book-abcd",
                             meta=BookMeta(title="T", author=None, lang="en"),
                             profile=profile_stub(pages=3), gate=None, epub=epub,
                             markdown_src=md, llm={"applied": 2, "skipped": 1})
      meta_json = json.loads((tmp_path / "book-abcd.metadata.json").read_text())
      assert meta_json["title"] == "T" and meta_json["pages"] == 3
      assert meta_json["sha256"].startswith(hashlib.sha256(b"EPUB").hexdigest())
      assert meta_json["llm_repair"] == {"applied": 2, "skipped": 1}
      assert (tmp_path / "book-abcd.md").read_text() == "# Ch\n\ntext\n"
      assert len(paths) == 2
  def test_write_sidecars_no_md(tmp_path):  # markdown_src=None ⇒ only .metadata.json
  def test_html_to_markdown_skips_when_pandoc_missing(monkeypatch): ...
      # monkeypatch subprocess.run FileNotFoundError ⇒ raises MarkdownUnavailable
  ```
  Run → FAIL. Implement `sidecars.py`: metadata dict exactly `{title, author, lang, profile: profile.route.value, pages, sha256: sha256_of(epub), gate_status: gate.status if gate else None, llm_repair: llm}` written with `json.dumps(..., ensure_ascii=False, indent=2)` to `library / f"{stem}.metadata.json"`; markdown copied via `shutil.copyfile` to `f"{stem}.md"`.
- [ ] Pipeline wiring: `Config.emit_markdown` from env truthy `"1"/"true"/"yes"`; `_postprocess` (after `build_epub`) when `cfg.emit_markdown`: `html_to_markdown(<final html file>, out_dir/"book.md")` wrapped in try/except → warn + `None` (sidecar loss never fails a conversion — review focus 5); store on `_Outcome`: `meta` (already computed) and `markdown`. Publish block after `os.replace(staging, published)` and `write_report` — metadata.json **always** ships, `.md` only when `cfg.emit_markdown`:
  `reports += write_sidecars(library=cfg.library, stem=published.stem, meta=outcome.meta, profile=outcome.profile, gate=outcome.gate, epub=published, markdown_src=outcome.markdown if cfg.emit_markdown else None, llm=outcome.llm_report)` — sidecar paths join `ConvertResult.reports` (service just records paths; check `tests/test_service.py` assertions don't count reports, relax if they do).
- [ ] `tests/test_pipeline.py`: add integration-marker test (skip w/o pandoc+docling-free stub route via existing `force_route` fixtures): `PDF2EPUB_EMIT_MD=1` conversion of the tiny corpus PDF lands `*.md` + `*.metadata.json` beside the epub. Full suite → PASS. Commit: `feat(pipeline): markdown + metadata sidecars (PDF2EPUB_EMIT_MD)`.

### Task 6 — Preserve original image filenames in the EPUB

**Files:** Modify `src/pdf2epub/package.py` (new `restore_media_names` + call at end of `build_epub` after `result.returncode == 0` check), `tests/test_package.py` (strict assertion replacing the relaxed `assert media` from b302), new unit test with a synthetic zip.
**Consumes:** zip entries `*/media/file<N>.<ext>` (pandoc ≥3.7) or original names (3.1). **Produces:**
```python
def restore_media_names(epub: Path, ordered_names: list[str]) -> int  # renamed count
```

- [ ] Failing unit test (no pandoc needed — synthetic EPUB-shaped zip with stored-first `mimetype`):
  ```python
  def test_restore_media_names_rewrites_entries_and_hrefs(tmp_path):
      epub = tmp_path / "b.epub"
      with zipfile.ZipFile(epub, "w") as z:
          z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")  # stored: set compress_type=ZIP_STORED
          z.writestr("EPUB/text/chap1.xhtml", '<img src="../media/file0.jpg"/>')
          z.writestr("EPUB/media/file0.jpg", b"J"), z.writestr("EPUB/media/file1.png", b"P")
      assert restore_media_names(epub, ["plate-01.jpg", "cover-art.png"]) == 2
      names = zipfile.ZipFile(epub).namelist()
      assert "mimetype" == names[0]  # still first
      assert any(n.endswith("plate-01.jpg") and n.startswith("EPUB/media/") for n in names)
      html = zipfile.ZipFile(epub).read("EPUB/text/chap1.xhtml").decode()
      assert 'src="../media/plate-01.jpg"' in html and "file0" not in html
  def test_restore_media_names_collision_keeps_pandoc_name(tmp_path):
      # two entries mapping onto the same target name → 0 renamed, file untouched-but-valid
  ```
  Run → FAIL. Implement: two-pass `zipfile` — pass 1 read all entries to memory (books are ≪RAM here), derive renames `{old: new}` for entries matching `r"^(.*/)media/file(\d+)\.(.+)$"` with `int(idx) < len(ordered_names)`; target = `prefix + "media/" + Path(ordered_names[idx]).stem + "." + entry_ext`; drop any rename whose target collides with a kept entry or another rename (review focus 2); href rewrite = literal replace of `media/file<N>.<ext>` in entries ending `.xhtml`/`.html`. Pass 2 write new zip: `mimetype` first with `ZIP_STORED`, everything else `ZIP_DEFLATED`; `os.replace` over the original. Whole body wrapped by the *caller* in try/except Exception → `log.warning("media rename skipped: %s")` (fail-safe, design §2).
- [ ] Wire in `build_epub` after the `returncode != 0` guard: compute `ordered_names` = unique original image basenames in spine order — scan `chapter_files` text in order for `src="([^"]+)"`, keep only names present in `cwd` staged image set (captured from `_stage_images(images_dir, cwd)` before staging — have `_stage_images` return the list of names it staged); call `restore_media_names(out, ordered)`, log count.
- [ ] `tests/test_package.py`: make the b302-relaxed assertion strict for both pandoc behaviors: after `build_epub` with images named `plate-01.jpg`/`plate-02.jpg`, assert `any(n.endswith("plate-01.jpg") for n in namelist())`. Full suite → PASS. Commit: `feat(package): keep original image filenames across pandoc media renaming`.

### Task 7 — Local-first LLM repair pass

**Files:** Create `src/pdf2epub/llm_repair.py`, `tests/test_llm_repair.py`; modify `config.py`, `pipeline.py` (`_postprocess` between `convert_math` and `split_chapters`, `_Outcome.llm_report`), `tests/test_config.py`, README.
**Consumes:** final postprocessed HTML `str`; `cfg.llm_*`. **Produces:**
```python
# llm_repair.py — stdlib only; monkeypatch target is urlopen
@dataclass
class RepairReport: model: str; base_url: str; applied: int; skipped: int; edits: list[dict]  # base_url never carries the key
def enabled(cfg: Config) -> bool                 # bool(cfg.llm_base_url)
def chat(prompt: str, cfg: Config) -> str        # POST {base}/chat/completions; urlopen; Bearer iff key
def parse_edits(raw: str) -> list[dict]          # strips ``` fences; first { .. last }
def apply_edits(html: str, edits: list[dict], max_edits: int) -> tuple[str, list[dict], list[dict]]
def repair_html(html: str, cfg: Config) -> tuple[str, RepairReport]  # chunks ≤ cfg.llm_chunk_chars at <h[1-6] boundaries
# --- layout pass (§1b) ---
def layout_enabled(cfg: Config) -> bool          # bool(cfg.llm_base_url) and cfg.llm_layout
def page_fragments(html: str) -> list[tuple[int, str]]  # [(page_no, str_of_data-page_div)] via postprocess._page_elements; pages without marker → []
def render_page(src_pdf: Path, page_no: int, max_edge: int = 1024) -> bytes  # fitz (import inside), JPEG
def vision_chat(prompt: str, jpeg: bytes, cfg: Config) -> str  # content-parts msg; data:image/jpeg;base64
def repair_layout(html: str, src_pdf: Path, cfg: Config) -> tuple[str, list[dict]]  # per-page propose+verify, ≤2 calls/page; never raises
```
Config additions (all via `Config.from_env`, same optional pattern): `llm_base_url: str = ""`, `llm_model: str = "default"`, `llm_api_key: str = ""`, `llm_timeout: int = 120`, `llm_max_edits: int = 200`, `llm_chunk_chars: int = 48000`, `llm_layout: bool = False` (PDF2EPUB_LLM_LAYOUT truthy), `llm_vision_model: str = ""` (empty ⇒ llm_model), `llm_layout_max_pages: int = 12`.

- [ ] Failing `tests/test_llm_repair.py` (monkeypatch `llm_repair.urlopen`):
  ```python
  def test_enabled_only_with_base_url(): assert enabled(cfg(base_url="")) is False
  def test_happy_path_applies_edits(monkeypatch):
      reply = json.dumps({"edits": [{"find": "helIo world", "replace": "hello world", "why": "typo"}]})
      monkeypatch.setattr(llm_repair, "urlopen", fake_urlopen(reply))
      out, rep = repair_html("<p>helIo world</p>", cfg(base_url="http://x/v1"))
      assert out == "<p>hello world</p>" and rep.applied == 1 and rep.skipped == 0
  def test_non_substring_find_is_skipped(...): # applied==0, skipped==1, html unchanged
  def test_code_fenced_reply_parsed(...):      # "```json\n{...}\n```" works
  def test_bad_json_retries_then_skips(...):  # urlopen called ≤2 (second without response_format); report 0/0, no raise
  def test_timeout_skips(...):                # fake raises URLError → repair_html returns (html, report 0/0)
  def test_max_edits_cap(...):                # 3 edits, cap 2 → third skipped
  def test_bearer_header_iff_key(...):        # capture Request object: header present iff cfg.llm_api_key
  def test_chunking_multiple_calls(...):      # html > chunk_chars at 2 <h2> boundaries → 2 chat calls
  ```
  Run → FAIL. Implement `llm_repair.py` (system prompt per design §1: conservative cleaner, `find` MUST be verbatim substring, JSON-only reply; request body `{model, messages, temperature: 0}` + `response_format: {"type":"json_object"}` first attempt).
- [ ] Pipeline hook in `_postprocess` after `html, formulas = convert_math(html)`:
  ```python
  llm_report = None
  if llm_repair.enabled(cfg):
      html, rep = llm_repair.repair_html(html, cfg)   # never raises (all failures caught inside)
      llm_report = asdict(rep)
      (out_dir / "llm-repair.json").write_text(json.dumps(llm_report, ensure_ascii=False, indent=2))
  ```
  Carry `llm_report` on `_Outcome` into Task 5's sidecar call. `tests/test_config.py`: from_env defaults + overrides. README: "LLM assist (local-first)" section with copy-paste env examples for `llama-server` (`http://127.0.0.1:8080/v1`), Ollama (`http://host:11434/v1`), llama-swap (routes on `PDF2EPUB_LLM_MODEL`), OpenAI — plus the non-goal statement (model proposes edits; we never execute model-written code).
- [ ] Layout pass failing tests in `tests/test_llm_repair.py` (monkeypatch `llm_repair.urlopen` + `llm_repair.render_page`):
  ```python
  def test_layout_disabled_by_default(): assert layout_enabled(cfg(llm_layout=False)) is False
  def test_page_fragments_splits_by_data_page():  # html with 2 <div data-page="N"> → [(1,...),(2,...)] content preserved
  def test_repairs_applied_per_page(monkeypatch):  # fake vision replies {"edits":[...]}, {"issues":[]} → page edited, entry {page:1, applied:1, verified:True}
  def test_non_substring_find_skipped_on_page(...)
  def test_page_cap_prioritizes_flagged(cfg, monkeypatch):  # max_pages=1 + flagged page 7 → only page 7 called; others listed skipped
  def test_vision_error_skips_page(monkeypatch):   # urlopen raises → repair_layout returns (html, [entries…]) no raise
  def test_render_page_import_error_skips_pass(...):  # fitz missing (monkeypatch import) → ([], report-only) warn, html unchanged
  ```
  Run → FAIL. Implement per design §1b: propose prompt = page image + page HTML fragment, same `{"edits":[...]}` contract (system prompt adds layout-fix guidance: heading levels, `<p>`→`<table>`, column order, furniture, hyphenation); verify call shows image + edited fragment, reply `{"issues": [...]}` logged only; page order = classifier-flagged first (profile flags) then ascending, over-cap skipped; edits applied via shared `apply_edits` with `cfg.llm_max_edits` shared budget across pages.
- [ ] Second pipeline hook after the text-repair hook:
  ```python
  if llm_repair.layout_enabled(cfg):
      html, layout_entries = llm_repair.repair_layout(html, meta_src_or_src_pdf, cfg)
      llm_report = {**(llm_report or {}), "layout": layout_entries}
      (out_dir / "llm-repair.json").write_text(json.dumps(llm_report, ensure_ascii=False, indent=2))
  ```
  (src page numbers refer to the *conversion window*: fragment page_no is docling's data-page value — pass it straight to render_page, which indexes `fitz` pages 0-based ⇒ `page_no - 1`). Full suite → PASS. Commit: `feat(pipeline): opt-in vision layout repair pass with visual verify`.

### Task 8 — Integrate & PR

- [ ] `python -m pytest tests/ -q` green; `ruff check .` if configured (check pyproject); update README "Usage" (batch, overrides, sidecars, repair) and CHANGELOG-ish section.
- [ ] Push branch, open PR against `master` referencing the spec; CI must go green (same jobs as PR #1; dependabot config inert until merge).
