"""Tests for the EPUBCheck gate (spec §7.5, Task 11).

Two kinds of test live here, mirroring ``tests/test_package.py``:

* Toolchain tests shell out to the real EPUBCheck (5.1.0, ``tools/epubcheck.jar``)
  and a real pandoc-built book, because a gate that never validates a real file
  proves nothing. They skip only when java, pandoc, or the jar is genuinely
  absent from this host.
* Contract tests monkeypatch ``subprocess.run`` and assert the exact argv, the
  report-line counting, and the ``GateUnavailable`` contract, so a regression in
  the infrastructure-vs-book distinction is caught without paying the ~8 s JVM
  start twice.

The jar is resolved the same way :class:`pdf2epub.config.Config` resolves it —
``EPUBCHECK_JAR`` when set, otherwise the repository ``tools/epubcheck.jar`` —
so the suite exercises the shipped default instead of skipping whenever the
optional environment variable happens to be unset.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from pdf2epub.config import Config
from pdf2epub.package import BookMeta, build_epub
from pdf2epub.validate import GateResult, GateUnavailable, epubcheck

CSS = Path(__file__).resolve().parents[1] / "reader.css"

JAR = Config.from_env(os.environ).epubcheck_jar
_MISSING = [
    name
    for name, present in (
        ("java", shutil.which("java") is not None),
        ("pandoc", shutil.which("pandoc") is not None),
        (f"epubcheck jar at {JAR}", JAR.is_file()),
        (f"stylesheet at {CSS}", CSS.is_file()),
    )
    if not present
]

requires_gate = pytest.mark.skipif(
    bool(_MISSING), reason="missing gate toolchain: " + ", ".join(_MISSING)
)

# EPUBCheck 5.1.0 report excerpts used by the counting/contract tests: the
# machine-readable ``Messages:`` summary is what tells a completed validation
# apart from a JVM that died before it could report anything.
_REPORT_WITH_ERRORS = (
    "Validating using EPUB version 3.3 rules.\n"
    "ERROR(HTM-006): /tmp/broken.epub/OEBPS/content.opf(12,4): "
    'An attribute value specified for an XML attribute must be a valid URI.'
    "\n"
    "FATAL(RSC-002): /tmp/broken.epub(-1,-1): Required META-INF/container.xml "
    "resource could not be found.\n"
    "ERROR(OPF-022): /tmp/broken.epub/OEBPS/content.opf(4,2): Referenced file "
    '"missing.css" does not exist.\n'
    "WARNING(NAV-010): /tmp/broken.epub/EPUB/nav.xhtml(9,8): toc nav element "
    "must have a role attribute.\n"
    "WARNING(NAV-012): /tmp/broken.epub/EPUB/nav.xhtml(9,8): Page-list nav "
    "element is missing.\n"
    "INFO(PKG-030): /tmp/broken.epub: Some info here.\n"
    "Check finished with errors\n"
    "Messages: 1 fatal / 2 errors / 2 warnings / 1 info\n"
    "\nEPUBCheck completed\n"
)
_OK_REPORT = (
    "Validating using EPUB version 3.3 rules.\n"
    "No errors or warnings detected.\n"
    "Messages: 0 fatals / 0 errors / 0 warnings / 0 infos\n"
    "\nEPUBCheck completed\n"
)


class _FakeRun:
    """``subprocess.run`` stand-in that records the call and replays a report."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": [str(part) for part in cmd], **kwargs})
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, self.stderr)


@pytest.fixture(scope="module")
def epubcheck_jar() -> Path:
    """The jar under test: ``EPUBCHECK_JAR``, else ``tools/epubcheck.jar``."""
    return JAR


@pytest.fixture(scope="module")
def good_epub(tmp_path_factory) -> Path:
    """A real EPUB3 built by Task 10's :func:`build_epub` (module-scoped: one JVM run)."""
    root = tmp_path_factory.mktemp("gate")
    chapters = root / "ch"
    chapters.mkdir()
    for name, heading in (("chapter-00.html", "Alpha"), ("chapter-01.html", "Beta")):
        (chapters / name).write_text(
            f"<html><body><h2>{heading}</h2><p>Body text for {heading}.</p></body></html>",
            encoding="utf-8",
        )
    out = root / "good.epub"
    build_epub(
        sorted(chapters.glob("chapter-*.html")),
        chapters,
        BookMeta("Gate Book", None, "en"),
        CSS,
        out,
    )
    return out


@pytest.fixture
def dummy_epub(tmp_path) -> Path:
    """A placeholder ``.epub`` for the contract tests: the JVM is mocked, so only
    the path is observable and building a real book would add a pandoc dependency
    these tests do not need."""
    epub = tmp_path / "stub.epub"
    with zipfile.ZipFile(epub, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
    return epub


@pytest.fixture
def fake_jar(tmp_path) -> Path:
    """A placeholder jar path for the mocked contract tests: ``epubcheck`` pre-checks
    ``is_file`` before the (mocked) JVM call, and the real jar is not committed to
    git, so these tests must pass on a clean checkout."""
    jar = tmp_path / "epubcheck.jar"
    jar.write_bytes(b"not a real jar")
    return jar


@pytest.fixture
def monkeypatch_run(monkeypatch):
    """Patch ``subprocess.run`` with a :class:`_FakeRun`; return the instance factory."""

    def _install(fake: _FakeRun) -> _FakeRun:
        monkeypatch.setattr(subprocess, "run", fake)
        return fake

    return _install


# --------------------------------------------------------------------------
# toolchain: the real EPUBCheck
# --------------------------------------------------------------------------
@requires_gate
def test_good_epub_passes(good_epub, epubcheck_jar):
    """Brief's test: a pandoc-built book clears the gate with no errors."""
    res = epubcheck(good_epub, epubcheck_jar)
    assert isinstance(res, GateResult)
    assert res.ok and res.errors == 0
    assert "EPUBCheck completed" in res.output


@requires_gate
def test_bad_epub_fails(tmp_path, epubcheck_jar):
    """Brief's test: a zip with a mimetype and no container fails the gate."""
    bad = tmp_path / "broken.epub"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("mimetype", "application/epub+zip")  # no container -> errors
    res = epubcheck(bad, epubcheck_jar)
    assert not res.ok and res.errors > 0
    assert "container.xml" in res.output


@requires_gate
def test_fatal_severity_counts_as_error(tmp_path, epubcheck_jar):
    """EPUBCheck reports a missing container as ``FATAL(``; the gate must not call that zero errors."""
    bad = tmp_path / "no-opf.epub"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'version="1.0"><rootfiles/></container>',
        )
    res = epubcheck(bad, epubcheck_jar)
    assert not res.ok and res.errors > 0


@requires_gate
def test_corrupt_jar_is_unavailable_not_a_failure(tmp_path, good_epub):
    """A jar the JVM refuses to load is infrastructure, not a failing book."""
    fake_jar = tmp_path / "not-a-real.jar"
    fake_jar.write_bytes(b"this is not a zip, let alone a jar")
    with pytest.raises(GateUnavailable):
        epubcheck(good_epub, fake_jar)


# --------------------------------------------------------------------------
# contract: argv, counting, unavailable
# --------------------------------------------------------------------------
def test_command_is_java_jar_epub(monkeypatch_run, dummy_epub, fake_jar, monkeypatch):
    """Brief's argv exactly: ``java -jar <jar> <epub>``, captured, 300 s timeout."""
    fake = monkeypatch_run(_FakeRun(0, _OK_REPORT))
    res = epubcheck(dummy_epub, fake_jar)
    call = fake.calls[0]
    assert call["cmd"] == ["java", "-jar", str(fake_jar), str(dummy_epub)]
    assert call["capture_output"] is True
    assert call["timeout"] == 300
    assert res.ok and res.errors == 0 and res.warnings == 0


def test_counts_are_report_lines_not_the_summary(monkeypatch_run, dummy_epub, fake_jar):
    """``ERROR(``/``FATAL(``/``WARNING(`` lines are counted; the ``Messages:`` line is not."""
    monkeypatch_run(_FakeRun(1, stdout=_REPORT_WITH_ERRORS))
    res = epubcheck(dummy_epub, fake_jar)
    assert not res.ok
    assert res.errors == 3  # two ERROR( + one FATAL(
    assert res.warnings == 2
    assert "NAV-010" in res.output


def test_counts_include_stderr(monkeypatch_run, dummy_epub, fake_jar):
    """EPUBCheck has historically written parts of its report to stderr."""
    monkeypatch_run(
        _FakeRun(
            1,
            stdout="Messages: 1 fatal / 1 error / 1 warning\n",
            stderr='ERROR(OPF-022): boom\nWARNING(NAV-010): meh\n',
        )
    )
    res = epubcheck(dummy_epub, fake_jar)
    assert res.errors == 1
    assert res.warnings == 1


def test_missing_jar_raises_unavailable(tmp_path, dummy_epub):
    """A jar that is not there is reported, not run and not silently failed."""
    with pytest.raises(GateUnavailable):
        epubcheck(dummy_epub, tmp_path / "absent.jar")


def test_missing_java_raises_unavailable(monkeypatch_run, dummy_epub, fake_jar):
    """No ``java`` on PATH raises GateUnavailable, not FileNotFoundError."""

    def _raise(_cmd, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory: 'java'")

    monkeypatch_run(_raise)
    with pytest.raises(GateUnavailable):
        epubcheck(dummy_epub, fake_jar)


def test_timeout_raises_unavailable(monkeypatch_run, dummy_epub, fake_jar):
    """A hung JVM has no verdict to report, so the gate is unavailable."""

    def _raise(_cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=_cmd, timeout=kwargs.get("timeout", 300))

    monkeypatch_run(_raise)
    with pytest.raises(GateUnavailable):
        epubcheck(dummy_epub, fake_jar)


def test_jvm_death_without_report_raises_unavailable(monkeypatch_run, dummy_epub, fake_jar):
    """Exit != 0 with no EPUBCheck report at all (OOM, bad manifest) is unavailable."""
    monkeypatch_run(_FakeRun(1, stderr="Error: Could not find or load main package"))
    with pytest.raises(GateUnavailable):
        epubcheck(dummy_epub, fake_jar)
