"""OCRmyPDF prepass for the scan route.

Builds and runs the ocrmypdf command that adds a text layer to a
scanned PDF before extraction. The flag list is the one verified
against ocrmypdf 17.4.2 on the host: ``--force-ocr`` alone (it is
mutually exclusive with ``--skip-text``/``--redo-ocr``), an integer
``--oversample``, repeated ``-l`` language flags (``--tesseract-language``
with multiple values is rejected), and ``--optimize 1`` (levels 2-3 need
the ``pngquant`` binary, which is not installed here). ``--clean`` is
dropped for the same reason (needs ``unpaper``).

Every failure is loud: a missing ``ocrmypdf`` binary, a timeout, a non-zero
exit, or an output file that is missing or empty after an exit-0 run all
raise :class:`PrepassError`. ``prepass`` never returns ``src`` as a fallback,
because an un-OCRed scan reaching the text extractor would silently produce
an empty book.

The language list comes from the configuration (``Config.ocr_languages``,
default ``("eng", "chi_sim")``, overridable per call and via
``PDF2EPUB_OCR_LANGS``); it is never hardcoded here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pdf2epub.config import Config

OCRMYPDF_PROG = "ocrmypdf"
JPEG_QUALITY = 60
# Levels 2-3 require pngquant (absent, no sudo); level 1 verified to run.
OPTIMIZE_LEVEL = 1


class PrepassError(RuntimeError):
    """The prepass could not produce a usable OCR'd PDF.

    Raised for every failure mode — missing ``ocrmypdf`` binary, timeout,
    non-zero exit, and an output file that is missing or empty after a
    supposedly successful run. The prepass never falls back to ``src``
    silently: an un-OCRed scan reaching the text extractor would yield an
    empty book, so failures are loud by design and the pipeline's attempt
    loop (Task 13) turns them into quarantine + report.
    """


def _lang_tokens(langs: tuple[str, ...]) -> list[str]:
    """Split, strip and drop empty language tokens (``"eng , chi_sim"`` -> two)."""
    tokens: list[str] = []
    for value in langs:
        for part in value.split(","):
            token = part.strip()
            if token:
                tokens.append(token)
    return tokens


def prepass(
    src: Path,
    cfg: Config,
    workdir: Path,
    oversample: float | None = None,
    langs: tuple[str, ...] | None = None,
) -> Path:
    """Run the ocrmypdf prepass on ``src``; return the OCR'd PDF in ``workdir``."""
    dst = workdir / "ocr.pdf"
    effective_oversample = cfg.oversample if oversample is None else oversample
    effective_langs = cfg.ocr_languages if langs is None else langs

    try:
        oversample_arg = str(int(effective_oversample))
    except (ValueError, OverflowError) as exc:  # nan/inf config values
        raise PrepassError(f"invalid oversample value: {effective_oversample!r}") from exc

    cmd = [
        OCRMYPDF_PROG,
        "--output-type",
        "pdf",
        "--force-ocr",
        "--oversample",
        oversample_arg,
        "--deskew",
        "--jpeg-quality",
        str(JPEG_QUALITY),
        "--optimize",
        str(OPTIMIZE_LEVEL),
        "-j",
        "1",
    ]
    for lang in _lang_tokens(effective_langs):
        cmd += ["-l", lang]
    cmd += [str(src), str(dst)]

    workdir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            cmd,
            check=False,  # returncode is inspected below to raise PrepassError
            capture_output=True,
            text=True,
            timeout=cfg.job_timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise PrepassError(
            f"ocrmypdf binary not found (install ocrmypdf to use the scan route): {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PrepassError(
            f"ocrmypdf timed out after {cfg.job_timeout_seconds}s on {src}"
        ) from exc

    if result.returncode != 0:
        raise PrepassError(
            f"ocrmypdf exited {result.returncode}: {(result.stderr or '').strip()[-500:]}"
        )

    # A zero exit that produced nothing usable is still a failure: returning
    # ``dst`` here would hand the extractor an unopenable or empty pdf.
    if not dst.exists() or dst.stat().st_size == 0:
        raise PrepassError(
            f"ocrmypdf exited 0 but produced no output at {dst} "
            f"(stderr tail: {(result.stderr or '').strip()[-200:]})"
        )
    return dst
