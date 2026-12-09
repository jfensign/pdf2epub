
## Task 12+13 — dea3142 + a97685d (worker del_mxfriqcb_114d attempt-3, killed by watchdog AFTER committing; final bg verification died mid-run)
- Controller verified: 182 passed 3 deselected; pipeline+report 11 passed; integration prepass test green (2.3s).
- Repo truth: SDD history lives in OUTER repo /home/joseph/llama-stack branch feat/pdf2epub (pdf2epub = subdir; path-limited commits only).
- Commits: dea3142 reports+repair (T12); a97685d pipeline w/ PrepassResult(pdf,pages), LOW_YIELD_CHARS_PER_PAGE (config.low_yield knob dropped), keep_below_kb real field (hack gone), stderr-tail forwarded on success, PdfFormatOption import fix.
- Reviewer del_mxfsme6l_vqxc dispatched (41bf044..a97685d) w/ full contract block + page-attribution pointer; verdict pending.

## Task 12+13 review — APPROVED with 1 Important fix (reviewer del_mxfsme6l_vqxc, verdict in .superpowers/sdd/2026-12-09-pdf2epub/review-T12-T13.md)
- Reviewer confirmed page-attribution mechanism valid (meta chars/pages denominator via PrepassResult.pages) — my earlier "contract block" gate language was WRONG vs plan; reviewer judged against real plan text. Standing rule reaffirmed: quote plan lines in reviewer prompts, never restate interfaces.
- Important: SCAN path → book_meta(src_pdf=ocr.pdf) → scanned books w/o /Title publish title "ocr". Fix worker del_mxfud5yu_cmoe dispatched (thread original src path to book_meta; test_scan_meta_uses_original_source). BASELINE PROVEN at a97685d via fresh worktree /tmp/wt-t13fix: 3 failed, 175 passed, 4 skipped, 3 deselected (the 3 = new failing tests; 4th skipped = integration).
- Also fixed pre-existing (in a97685d): ocr.pdf-title case.
- Minors logged (carry-forward to final review): report.json enum names not .values; gate output not in report.json; publish collision size-only check; extract1/ dir reuse; convert_file catch set narrower than docstring claims.
- Fix acceptance: fresh worktree at fix commit == 178 passed 3 deselected 4 skipped.

## Task 13 Important fix — DONE, commit 404d580 (worker del_mxfud5yu_cmoe, default model)
- _postprocess(meta_src_pdf=) threads original src to book_meta; comment explains ocr.pdf naming. New test test_scan_meta_uses_original_source passes.
- Controller verified: suite 183 passed, 3 deselected, 11.2s. T12/T13 CLOSED. HEAD=404d580. (Note: 178-acceptance figure was stale arithmetic; baseline a97685d full-suite was 178 passed/3 deselected pre-existing-failures-free — all green.)
- Default-model worker: clean <15-line discipline restored. gemini-high override = unreliable (3 kills + 1 no-op).
- NEXT: Task 14 (prompt task-14-prompts/implement.md ready, BASE=404d580).

## Task 14 — DONE, commit c826f05 (worker del_mxfupjqk_toh3, default model)
- service.py 208 + test_service.py 125; worker fixed own RUF100 before commit. Controller: 193 passed, 3 deselected, 11.9s; ruff clean.
- Reviewer del_mxfv4by0_sj75 dispatched (404d580..c826f05, package 13652B) w/ verbatim contract + failure-mode-#1 focus. Verdict pending.
- T15 prep done: task-15-context.md = plan 798-836 verbatim; task-15-prompts/implement.md written (cfg_env fixture caveat, startup double-recover caution).

## Task 14 review — Critical C1 → fix 4994725 → re-review: Minor only (APPROVED)
- Reviewer del_mxfv4by0_sj75 (404d580..c826f05): C1 Critical — sweep re-called queue.enqueue every poll for already-seen settled files; must record enqueue verdict in seen-entry + regression test.
- Fix 4994725: seen-entry 4-tuple (size, mtime, window_start, enqueued) service.py:111-124; verdict set once preserving window start; + error reasons + loop resilience; regression test sweep→drain FAILED→sweep→pending_count==0. Controller: suite green, ruff clean.
- Re-review del_mxfvzjc5_tggi (c826f05..4994725): "Minor only — no Critical/Important". Carried Minors: N1 service.py:229-234 log line drops quarantine pointer when result.error set; N2 FAILED file never retried until stamp changes — document operator requeue path near service.py:15.

## Task 15 — DONE commit 3ceaadf (CLI convert + serve commands)
- Plan §798-836 implemented per task-15-prompts (convert one-shot + serve = watch loop; exit codes + --device passthrough). Controller verified suite + ruff before proceeding.

## Task 16 — DONE commit 797821a (containerized deployment + GPU-aware E2E)
- E2E test_e2e_container.py: drop PDF→inbox, epubcheck-valid EPUB in library, idle container must not init CUDA. Fixture force-recreates container AND wipes work/jobs.sqlite3* (stale DONE row otherwise starves startup sweep).
- VERDICT: 1 passed, 70.33s (RTX 5090). Run detached (setsid nohup) because llama-swap pause kills this agent's own model route mid-run; llama-swap stopped/restored by script (user-authorized, ~90s serving outage).
- Disclosed deviations: PDF2EPUB_DEVICE default cuda→auto (GPU-less host boots CPU via resolve_device); HF_HOME=/models/hf (DOCLING_ARTIFACTS_PATH unsupported by docling 2.x); CONVERT_TIMEOUT_S=5400; corpus = 1 PDF (plan wanted 2-5) gitignored; book published with heading-staging no-op warning (export lacks data-page attrs) + tesserocr-missing prepass warning (route=text).
- Host truth: ONE RTX 5090 (32607MiB); llama-swap/strata serving holds ~30GB → GPU E2E requires serving pause.
- Env gotchas: .venv is uv-managed (no pip); editable install vanished mid-work → `uv pip install -e . --no-deps --python .venv/bin/python` (fixes test_real_extraction ModuleNotFoundError); ALWAYS run pytest+ruff from pdf2epub/ (repo-root ruff picks wrong config → 13 I001 false positives).
- Final gate: 207 passed, 1 skipped; ruff clean; commit 6 files +252/-2; compose index limited to pdf2epub hunks (verified no user strata hunks).
- NEXT: final whole-branch review (package review-final-3fa3684p..797821a.diff, 248KB) + finishing-a-development-branch.
