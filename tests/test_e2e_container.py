"""End-to-end container test: a real book dropped in ``inbox/`` becomes a valid EPUB.

Skipped unless ``PDF2EPUB_E2E_PDF`` points at a source PDF, e.g.::

    PDF2EPUB_E2E_PDF=tests/corpus/_OceanofPDF.com_...-Wouter_J_Hanegraaff.pdf \\
        python -m pytest tests/test_e2e_container.py -q -x -s

The test builds the compose service, drops the PDF into ``pdf2epub/inbox/``
(bind-mounted to ``/inbox``), waits for the watch loop to publish
``<stem>.epub`` + ``<stem>.report.json`` into ``pdf2epub/library/``, then
asserts the gate passed, the compose logs are traceback-free, and the idle
service never initialized CUDA outside a conversion job.

First run downloads torch cu126 plus docling/EasyOCR model weights into the
``pdf2epub-models`` volume; allow 30-90 minutes wall time.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    # skipif at collection time: without this the build fixture would run first.
    pytest.mark.skipif(
        not os.environ.get("PDF2EPUB_E2E_PDF"),
        reason="set PDF2EPUB_E2E_PDF to a PDF to run the container E2E",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[2]
INBOX = REPO_ROOT / "pdf2epub" / "inbox"
LIBRARY = REPO_ROOT / "pdf2epub" / "library"
BUILD_TIMEOUT_S = 3600  # torch cu126 wheel is ~2.5 GB on a cold cache
CONVERT_TIMEOUT_S = 5400  # 90 min: cold-start docling/EasyOCR model download + 345-page conversion on GPU
POLL_SECONDS = 15


def _compose(*args: str, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args],
        check=False,  # every caller inspects returncode itself
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.fixture()
def running_service():
    """Build the image and (re)start a FRESH container for this run."""
    build = _compose("build", "pdf2epub", timeout=BUILD_TIMEOUT_S)
    assert build.returncode == 0, f"compose build failed:\n{build.stderr[-4000:]}"
    # The queue DB lives in work/ (config.py: PDF2EPUB_DB default work/jobs.sqlite3).
    # A 'done' row for the same inbox path would make a rerun idle forever
    # (idempotence by design), so wipe the queue before recreating the container.
    # work/ is host-owned, so unlinking the container-owned DB is permitted.
    for stale in (REPO_ROOT / "pdf2epub" / "work").glob("jobs.sqlite3*"):
        os.remove(stale)
    # force-recreate: the container's entire log belongs to this run, so
    # log assertions never need a timezone-fragile --since filter.
    up = _compose("up", "-d", "--force-recreate", "pdf2epub", timeout=300)
    assert up.returncode == 0, f"compose up failed:\n{up.stderr[-4000:]}"
    yield


def _logs() -> str:
    return _compose("logs", "--no-color", "pdf2epub", timeout=120).stdout


def test_pdf_in_becomes_valid_epub_out(running_service):
    src = (REPO_ROOT / os.environ["PDF2EPUB_E2E_PDF"]).resolve()  # skipif guarantees set
    assert src.is_file(), f"PDF2EPUB_E2E_PDF not found: {src}"

    started_at = None  # noqa: F841 (kept out: see _logs() note above)
    LIBRARY.mkdir(parents=True, exist_ok=True)
    stale = sorted(LIBRARY.glob("*.epub")) + sorted(LIBRARY.glob("*.report.json"))
    for path in stale:  # judge only this run's outputs
        path.unlink()
    shutil.copyfile(src, INBOX / src.name)

    deadline = time.monotonic() + CONVERT_TIMEOUT_S
    epub = report = None
    while time.monotonic() < deadline:
        epubs = sorted(LIBRARY.glob("*.epub"))
        reports = sorted(LIBRARY.glob("*.report.json"))
        if epubs and reports and reports[0].stat().st_size > 0:
            # write_report runs after publish, so a non-empty report means done.
            epub, report = epubs[0], reports[0]
            break
        time.sleep(POLL_SECONDS)
    assert epub is not None and report is not None, (
        "no EPUB/report published within "
        f"{CONVERT_TIMEOUT_S}s; container log tail:\n{_logs()[-4000:]}"
    )

    data = json.loads(report.read_text())
    # Real report.json keys (pipeline.ReportData -> dataclasses.asdict).
    assert data["gate"]["status"] == "ok", (
        f"epubcheck gate did not run inside the image: {data['gate']}"
    )
    assert data["gate"]["ok"] is True, f"epubcheck gate failed: {data['gate']}"
    assert data["gate"]["errors"] == 0, f"gate errors: {data['gate']['errors']}"
    assert data["published"] is not None and Path(data["published"]).name == epub.name
    assert data["error"] is None, f"pipeline error recorded: {data['error']}"

    logs = _logs()
    assert "Traceback" not in logs, f"traceback in container logs:\n{logs[-4000:]}"

    idle = _compose(
        "exec",
        "-T",
        "pdf2epub",
        "python3",
        "-c",
        "import torch; assert not torch.cuda.is_initialized()",
        timeout=300,
    )
    assert idle.returncode == 0, (
        f"idle worker initialized CUDA (device default leaked?):\n{idle.stderr[-2000:]}"
    )

    _compose("down", "-t", "5", "pdf2epub", timeout=120)
