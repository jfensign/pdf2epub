"""Supervisor for the docling extraction worker (spec §7.3, §7.8).

Docling plus torch is roughly 2.5 GB of RSS per conversion, and a CUDA context
cannot be reclaimed inside a process that OOMed, so every conversion runs in a
child process that is allowed to die. This module is the parent side only: it
spawns ``python -m pdf2epub.worker``, enforces the job timeout, and reads the
artifacts the child left on disk. Nothing here imports docling or torch.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps runtime deps minimal
    from pdf2epub.config import Config
    from pdf2epub.models import Route

STDERR_TAIL_CHARS = 2000


class WorkerTimeout(Exception):
    """The extraction child exceeded ``Config.job_timeout_seconds``."""


class WorkerError(Exception):
    """The extraction child failed or produced no usable artifacts."""


@dataclass
class Intermediate:
    """Extraction artifacts on disk plus the metadata for §8.1 telemetry.

    ``meta`` carries the worker's ``intermediate.json`` verbatim, plus a
    ``warnings`` key holding the child's stderr tail whenever it exited 0 but
    still had something to say.
    """

    html_path: Path
    images_dir: Path
    meta: dict


def run_worker(
    pdf: Path,
    route: Route,
    force_ocr: bool,
    cfg: Config,
    workdir: Path,
    *,
    page_range: tuple[int, int | None] | None = None,
) -> Intermediate:
    """Run one extraction in a child process and return its artifacts.

    Raises:
        WorkerTimeout: the child outlived ``cfg.job_timeout_seconds``.
        WorkerError: the child exited non-zero, or its output is missing or
            unreadable. Both map to the §7.4 quarantine path.
    """
    out = Path(workdir) / "extract"
    out.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pdf2epub.worker",
        "--pdf",
        str(pdf),
        "--route",
        route.value,
        "--device",
        cfg.device,
        "--out",
        str(out),
    ]
    if force_ocr:
        cmd.append("--force-ocr")
    if page_range is not None:
        start, end = page_range
        cmd += ["--start-page", str(start)]
        if end is not None:
            cmd += ["--end-page", str(end)]

    try:
        completed = subprocess.run(
            cmd,
            check=False,  # the return code decides: non-zero becomes WorkerError below
            timeout=cfg.job_timeout_seconds,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerTimeout(
            f"extraction timed out after {cfg.job_timeout_seconds}s: {pdf}"
        ) from exc

    if completed.returncode != 0:
        tail = (completed.stderr or "").strip()[-STDERR_TAIL_CHARS:]
        raise WorkerError(
            f"extraction worker exited {completed.returncode} for {pdf}: {tail}"
        )

    html_path = out / "document.html"
    images_dir = out / "images"
    meta_path = out / "intermediate.json"
    if not html_path.is_file() or not meta_path.is_file():
        raise WorkerError(f"extraction produced no output for {pdf}: {out} is empty")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerError(f"unreadable intermediate.json for {pdf}: {exc}") from exc
    if not isinstance(meta, dict):
        raise WorkerError(f"unreadable intermediate.json for {pdf}: not an object")
    # A child can exit 0 while complaining — docling logs ``PARTIAL_SUCCESS`` and
    # model-download trouble to stderr — so the tail rides along instead of being
    # discarded. Truncated like the failure path, and never overwriting a
    # ``warnings`` field the worker chose to write itself.
    tail = (completed.stderr or "").strip()[-STDERR_TAIL_CHARS:]
    if tail:
        meta.setdefault("warnings", tail)
    images_dir.mkdir(parents=True, exist_ok=True)
    return Intermediate(html_path=html_path, images_dir=images_dir, meta=meta)
