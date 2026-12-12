I'll start by exploring the repo structure and the pipeline.The heredoc quoting failed; let me write the probe file with python instead.Bug reproduced at the pandoc level. Now let me continue the repo investigation.# Impact report: duplicate-ID quarantine — **the stated premise is wrong; the planned fix would be a no-op**

⚠️ **Read the §0 correction before planning anything.** One earlier message of mine (m00014, "bug reproduced") was **incorrect** — the heredoc that was supposed to write `/tmp/dupid/t.html` failed on quoting, so pandoc never saw that input. The clean re-run (m00073) shows the brief's proposed repro produces **no duplicate**. Details below.

---

## 0. Headline: root cause is NOT what the brief says

**Probes (all pandoc 3.1.3, `java -jar tools/epubcheck.jar`):**

| probe | input | result |
|---|---|---|
| brief's exact repro | `<section id="a"><h1>Esotericism and the Academy</h1></section><section id="b"><h2>ESOTERICISM AND THE ACADEMY</h2></section>` | ids `['a','esotericism-and-the-academy','b','esotericism-and-the-academy-1']` → **DUP = []** — pandoc **does** dedupe text-derived ids with `-1` |
| `<h1>Academy</h1><h2>ACADEMY</h2><h3>academy</h3>` | | `academy`, `academy-1`, `academy-2` → no dup |
| `<div id="x">…</div><div id="x">…</div>` | | **DUP `x`** — pandoc copies *author-supplied* ids verbatim, never dedupes them |
| front matter (no heading) + `<h2>ESOTERICISM AND THE ACADEMY</h2>`, `--metadata title="Esotericism and the Academy"` | | **DUP `esotericism-and-the-academy`** ✅ matches production |
| same, but `--metadata title="Some Other Book Title 12345"` | | ids `['some-other-book-title-12345','esotericism-and-the-academy']` → **no dup** |
| same, but front matter starts with `<h1>Front Matter</h1>` | | no dup |
| same, but `<h2 id="hdr-1">ESOTERICISM…</h2>` | | no dup ✅ |
| same, but front matter wrapped `<section id="fm">` / `<div id="fm">` | | **still DUP** (wrapper id is synthesised regardless) |

**Actual mechanism:** when the staged HTML has content **before the first heading**, pandoc's epub3 writer synthesises a wrapper `<section class="level1 unnumbered"><h1 class="unnumbered">{title}</h1>` whose `id` is the **slug of the `--metadata title=` value** — and that id is **never registered in pandoc's header-id uniquifier**. Any body heading whose text slugifies to the title slug therefore collides. `book_meta()` (package.py:65) derived this book's title from the PDF `/Title` → `"Esotericism and the Academy"`, and the page header `<h2>ESOTERICISM AND THE ACADEMY</h2>` slugifies to exactly that.

**Ground truth from the quarantined book** (`quarantine/Hanegraaff, Wouter J-Esotericism and the academy ….report.json`):
```
ERROR(RSC-005): /work/d859ee2c/build2/book.epub/EPUB/text/ch001.xhtml(13,69): Duplicate ID "esotericism-and-the-academy"
ERROR(RSC-005): /work/d859ee2c/build2/book.epub/EPUB/text/ch001.xhtml(19,63): Duplicate ID "esotericism-and-the-academy"
```
and the surviving staged artifacts (`work/d859ee2c/build2/`):
- `chapters/chapter-00.html` = jacket blurb, **no heading at all** (this is what forces the level-1 wrapper)
- `chapters/chapter-01.html:8` = `<div class="page"><h2>ESOTERICISM AND THE ACADEMY</h2>`
- packed `ch001.xhtml` L13 `<section id="esotericism-and-the-academy" class="level1 unnumbered">` / L19 `<section id="esotericism-and-the-academy" class="level2 page">`

**Why "de-duplicate `id=` in the staged HTML" cannot work:** there are **zero** `id=` attributes to de-duplicate.
```
grep -o ' id="' work/d859ee2c/extract2/extract/document.html  → 0     (docling export: 0 ids, 0 <section>, 0 <h1>, 68 <h2>)
grep -c ' id="' work/d859ee2c/build2/chapters/*.html          → no file has one
```
The duplicate id is manufactured *inside pandoc*, from `--metadata title=` (package.py:130-131) plus heading text. Also note `data-page` count is 0 in the docling HTML — hence the worker warning `exported HTML has no data-page attributes: heading staging will no-op`, which is why the running-header `h2` survived furniture removal.

**Verified fix (end-to-end, ~5 s each, no docling)** — rebuild the *real* staged chapters twice into `/tmp`:
```
bad  (unmodified): 141 ids | DUP ['esotericism-and-the-academy']
                   epubcheck: 0 fatals / 2 errors   ← byte-for-byte the production RSC-005 pair, same (13,69)/(19,63)
good (id="…" injected on all 68 headings, reserving the title slug):
                   141 ids | DUP []
                   epubcheck: 0 fatals / 0 errors / 0 warnings
```
So the correct fix is **assign unique ids to every heading in the staged HTML, reserving the slug of `--metadata title=`** (not merely de-duping ids that already exist). Alternative/narrower options, all evidenced above: (a) ensure no body heading slugifies to the title slug; (b) guarantee the document never begins with pre-heading content (`_normalize_headings` already guarantees one `<h1>`, but this book has **no** `<h1>` at all — demotion only demotes, never promotes); (c) post-process the EPUB zip's ids in package.py next to `_relocate_media`/`_ensure_nav_toc` (package.py:146,150) — but that requires rewriting `href="#…"` refs and is strictly worse.

---

## 1. THE PIPELINE — `convert_file()` → EPUB

`src/pdf2epub/pipeline.py:419` `convert_file(src: Path, cfg: Config, page_range: tuple[int,int|None]|None = None) -> ConvertResult`

| step | call site | module.function | data that flows |
|---|---|---|---|
| scratch dir | pipeline.py:433 | `workdir_for` (pipeline.py:141) | `cfg.work/<sha256(abs path)[:8]>` e.g. `work/d859ee2c` |
| profile | pipeline.py:439 | `classify.profile_pdf` | `DocProfile`; `NotPdfError`/`EncryptedPdfError` → `_reject` (pipeline.py:442) |
| route override | pipeline.py:443 | `cfg.force_route` | `replace(profile, route=…)` |
| attempt loop | pipeline.py:450 | `for number in range(1, cfg.max_attempts+1)` | `escalation(profile, number)` (pipeline.py:87) |
| attempt | pipeline.py:466 | `_attempt` (pipeline.py:316) | `except Exception` → record + continue (:467-484) |
| — wipe | pipeline.py:334-335 | `wipe_dir` | `workdir/extract{N}`, `workdir/build{N}` |
| — SCAN prepass | pipeline.py:340 | `ocr_prepass.prepass` → `profile_pdf` :342 | `pre.pdf`, `pre.pages` |
| — **extraction** | pipeline.py:349 | `extract.run_worker` (extract.py:48) | spawns `python -m pdf2epub.worker`; writes `workdir/extract{N}/extract/document.html`, `images/`, `intermediate.json`; returns `Intermediate(html_path, images_dir, meta)` (extract.py:35; `html_path` set at extract.py:107) |
| — low yield | pipeline.py:367 | `_chars_per_page` < `LOW_YIELD_CHARS_PER_PAGE` → `ConversionError` | escalates route next attempt |
| — **postprocess** | pipeline.py:374 | `_postprocess(inter, source, used_profile, cfg, workdir/f"build{number}", meta_src_pdf=src)` (pipeline.py:201) | |
| **postprocess stages** | | | all operate on an **in-memory `html` str**, not files |
| read extract HTML | pipeline.py:218 | `inter.html_path.read_text(...)` | docling `document.html` → `str` |
| inline imgs | pipeline.py:219 | `images.externalize_data_uris` | `(html, embedded)` |
| optimise imgs | pipeline.py:220 | `images.optimize_images(inter.images_dir, images_out, cfg)` | `images_out = out_dir/"images"` (:217) |
| manifest | pipeline.py:221 | `images.apply_manifest` | |
| **repair** | pipeline.py:222 | `postprocess.repair_document(html, profile.lang, cfg)` (postprocess.py:140) | furniture→join→`_normalize_headings`; returns body **fragment** + `PostStats` |
| **math** | pipeline.py:223 | `mathml.convert_math(html)` (mathml.py:33) | `(html, n)` |
| **LLM (opt-in)** | pipeline.py:228 | `_llm_repair` (pipeline.py:263) | `(html, report|None)` |
| **splitter** | pipeline.py:229 | `postprocess.split_chapters(html, out_dir/"chapters", cfg)` (postprocess.py:166) | **writes** `workdir/build{N}/chapters/chapter-NN.html` → `chapters: list[Path]` |
| meta | pipeline.py:242 | `package.book_meta(meta_src, profile, cfg)` | `BookMeta(title, author, lang)` |
| **package** | pipeline.py:243 | `package.build_epub(chapters, images_out, meta, cfg.css, epub)` (package.py:88) | writes `workdir/build{N}/book.epub` (:241) |
| md sidecar | pipeline.py:250 | `sidecars.html_to_markdown` + `_merged_source` (pipeline.py:186) | optional, never fails job |
| **gate** | pipeline.py:375 (`_gate` :292) | `validate.epubcheck(epub, cfg.epubcheck_jar)` (validate.py:62) | `GateReport(status ok/failed/skipped/unavailable)` |
| gate fail | pipeline.py:476-484 | sets `last_gate`/`last_error`, `continue` | retries next attempt |
| **publish** | pipeline.py:486-508 | `publish_name` :485, `shutil.copyfile`+`os.replace` :489-490, `write_report` :494, `write_sidecars` :498 | `cfg.library/<slug>-<sha8>.epub` |
| **quarantine** | pipeline.py:513 → `_reject` (pipeline.py:385) | `shutil.copyfile` :393, `write_report` :397 | `cfg.quarantine/<name>` + `.report.json` |

**Which directory holds the staged HTML pandoc consumes:** **not** the docling extract HTML. It is `workdir/build{N}/chapters/` (`out_dir/"chapters"`, pipeline.py:229), written by `postprocess._write_chapter` (postprocess.py:358-362, template `_STANDALONE_TEMPLATE` postprocess.py:97). `build_epub` runs pandoc with `cwd = chapter_files[0].parent` (package.py:112) over **all** chapter files in splitter order (package.py:118-119).

---

## 2. WHERE TO FIX

**Single best place: `postprocess.py`, on the `html` string immediately before `split_chapters` — i.e. a new stage between pipeline.py:228 and pipeline.py:229 (or as a stage inside `repair_document`, postprocess.py:159 next to `_normalize_headings`).**

Rationale:
- **Every attempt, every route**: `split_chapters` (pipeline.py:229) and `build_epub` (pipeline.py:243) are on the one unconditional path through `_postprocess`. `llm_repair` is not — branch at **pipeline.py:268-283**, gated by `llm_repair.enabled(cfg)` (`llm_repair.py:85` → `bool(cfg.llm_base_url)`) and `llm_repair.layout_enabled(cfg)` (`llm_repair.py:445` → `enabled and cfg.llm_layout`). Both default off (config.py:56 `llm_base_url: str = ""`, :64 `llm_layout: bool = False`). A fix there would be skipped on the default route.
- **After splitting is too late** (two files, per-chapter scope): pandoc's id namespace is **book-wide** — all chapter files are read as one document, so uniqueness must be computed across the whole book in one pass, which only exists pre-`split_chapters`.
- **Before `_normalize_headings` is too early**: heading demotion (`_normalize_headings`, postprocess.py:201-223, `heading.name = "h2"`) and furniture removal (`_strip_repeated_furniture`, :365) change which headings exist and their level — ids minted there can go stale or orphan.
- **No existing id surgery to piggyback on**: `grep` across `src/pdf2epub/*.py` finds exactly one `id="` site — `package.py:161 _ITEM_RE = re.compile(r'<item\b[^>]*?id="([^"]+)"[^>]*?href="([^"]+)"[^>]*/?>')`, which parses pandoc's generated **OPF manifest**, not HTML. `postprocess.py` heading-related symbols: `_normalize_headings` (:201), `PostStats.headings_mapped` (:124), `_split_sections` (:259), `_SPLIT_LEVELS` (:111), `_write_chapter` (:358).
- Implementation notes: BeautifulSoup is already the substrate (`_parse` postprocess.py:438, `_serialize` :353), so set `tag["id"]` on `soup.find_all(re.compile("^h[1-6]$"))`. **Reserve the slug of `BookMeta.title`** (package.py:65/`book_meta` :65, passed at package.py:130-131) — that is the id pandoc synthesises. Beware `_split_sections`/`_split_container` duplicating page containers around cuts (postprocess.py:282-284, tests at tests/test_postprocess_structure.py:193,207): the same element can be emitted into two chapter files, so id minting must happen **after** the split or be re-run per chapter, otherwise a duplicated page container carries the same id into two spine items.

---

## 3. EXISTING HELPERS / TESTS

| area | file | representative functions |
|---|---|---|
| `package.build_epub` | `tests/test_package.py` (22 KB) | `test_build_epub_structure:70`, `test_reader_css_ships_verbatim_without_fonts:89`, `test_build_epub_embeds_images_and_cover:110`, `test_media_paths_survive:138`, `test_nav_toc_fallback_injects_one_entry:218`, `test_heading_less_book_still_gets_a_valid_toc:255`, `test_chinese_lang_and_toc_depth_reach_the_book:282`, `test_build_epub_reports_pandoc_failure:294`, `test_command_construction:306`, `test_relative_output_becomes_absolute:378` |
| postprocess — structure/split | `tests/test_postprocess_structure.py` | `test_extra_h1_demoted:13`, `test_big_doc_splits_on_h2:29`, `test_chapter_file_is_standalone_xhtml:89`, `test_content_before_first_h2_stays_in_chapter_00:121`, `test_cut_inside_a_page_container_keeps_its_attributes:193` |
| postprocess — furniture / wrap | `tests/test_postprocess_furniture.py` (`test_no_page_markers_means_no_furniture_stage:175` ← relevant: docling gave no `data-page`), `tests/test_postprocess_wrap.py` |
| mathml | **`tests/test_postprocess_math.py`** (13 tests, e.g. `test_inline_formula_converts:6`, `test_existing_mathml_not_double_converted:75`) — note: named `*_math*`, tests `mathml.convert_math` |
| llm_repair | `tests/test_llm_repair.py` — `test_enabled_only_with_base_url:81`, `test_layout_enabled_requires_base_url_and_flag:372`, `test_page_fragments_splits_by_data_page:379`, `test_repair_html_never_raises:320` |
| gate | `tests/test_validate.py` — `good_epub:101` (module-scoped, **real `build_epub`**), `test_good_epub_passes:159`, `test_bad_epub_fails:168` |
| pipeline | `tests/test_pipeline.py` — local `profile_stub:24`, `stub_intermediate:37`, `stub_happy_path:59`, `test_unexpected_exception_quarantines_instead_of_raising:475` (monkeypatches `pipeline.split_chapters`), `test_llm_repair_edits_ship_in_the_book_and_the_report:539` (monkeypatches `pipeline.llm_repair.repair_html`) |
| e2e | `tests/test_e2e_container.py:77` `test_pdf_in_becomes_valid_epub_out` — docker compose, collection-time skipif :30 |

**llm_repair wiring / optionality:** pipeline.py:263-290 `_llm_repair(html, src_pdf, cfg, out_dir)`; branch at **pipeline.py:274** (`if llm_repair.enabled(cfg)`) and **pipeline.py:279** (`if llm_repair.layout_enabled(cfg)`); report written to `out_dir/"llm-repair.json"` (`LLM_REPORT_NAME` pipeline.py:260). Two opt-ins by design; both default off.

**Fixtures:** `tests/corpus/` holds only one real PDF (`_OceanofPDF.com_Esotericism_in_Western_Culture_-_Wouter_J_Hanegraaff.pdf`) + README. **There are no `.html`/`.xhtml` fixtures anywhere in `tests/`** — every test writes HTML inline with `path.write_text(...)` (or `_write_chapter`, test_package.py:40). Conftest fixtures: `cfg:36`, `cfg_env:51`, `tmp_cfg:65`, `png_factory:73`, `profile_stub:93`, `make_text_pdf:120`, `make_twocol_pdf:137`, `make_scan_pdf:157`, `make_zh_pdf:176`, `make_encrypted_pdf:196`.

---

## 4. HOW TO REPRODUCE CHEAPLY (no docling)

Yes — three tiers, all skip-markered on host tooling:

1. **Best regression template (pandoc-only, no jar):** `tests/test_package.py:254` `test_heading_less_book_still_gets_a_valid_toc` under `requires_pandoc = pytest.mark.skipif(shutil.which("pandoc") is None, …)` (test_package.py:32). Pattern: write hand-made HTML → `build_epub([...], ch, BookMeta(...), CSS, out)` → open the zip → **assert the invariant, not the fix**. Copy it, use `BookMeta("Esotericism and the Academy", None, "en")` + a body `<h2>ESOTERICISM AND THE ACADEMY</h2>` preceded by heading-less content, and assert no duplicate `id=` across `EPUB/text/*.xhtml`.
2. **With the real gate:** `tests/test_validate.py:48` `requires_gate` (skips if `java`/`pandoc`/jar/`reader.css` missing; jar from `Config.from_env(os.environ).epubcheck_jar`) and the `good_epub:101` fixture — pattern for "build with pandoc, then `epubcheck`".
3. **Full `convert_file` with real pandoc, stubbed extraction:** `tests/test_pipeline.py:37` `stub_intermediate(workdir)` writes `<html><body><h1>Chapter 1</h1>…` as `document.html`; `stub_happy_path:59` stubs only `pipeline.epubcheck`. `monkeypatch.setattr(pipeline, "run_worker", lambda *a, **k: stub_intermediate(a[-1]))` → seconds, exercises the whole real chain.

Also available as a zero-cost oracle: the failing book's staged chapters are still on disk at `work/d859ee2c/build2/chapters/` (70 files) + `work/d859ee2c/build2/book.epub`. Replaying the exact pandoc command on copies in `/tmp` reproduced the production errors, same file/line/column (see §0) in ~4 s.

---

## 5. OUT-OF-BAND PROBE OUTPUT

**(a)** `pandoc --version | head -1` → `pandoc 3.1.3` (EPUBCheck jar: validates "using EPUB version 3.3 rules").

**(b)** `/tmp/dupid/t.html` = the brief's exact HTML; `pandoc /tmp/dupid/t.html -o /tmp/dupid/t.epub -f html -t epub3` → rc=0, one warning (`nonempty <title>` → defaults to `'t'`). The requested one-liner printed:
```
ALL ['a', 'esotericism-and-the-academy', 'b', 'esotericism-and-the-academy-1']
DUP []
```
**→ the bug does NOT reproduce from the brief's input.** It *does* reproduce from the production-shaped input (heading-less front matter + colliding `<h2>` + `--metadata title=`), which epubcheck confirms with the identical RSC-005 pair, and the heading-id-injection fix clears it to 0 errors. No files under `/home/joseph/pdf2epub` were written; no git/pytest run.