"""Tests for the per-job conversion report (Task 12, spec §8)."""

import json

import pytest

from pdf2epub.models import DocProfile, Lang, Route
from pdf2epub.report import Attempt, GateReport, ReportData, write_report


@pytest.fixture
def profile_stub():
    """A :class:`DocProfile` *instance* for report tests.

    ``conftest.profile_stub`` is a factory because ``test_package.py`` calls it;
    the plan's report test is written against an instance, so this module-local
    fixture shadows the factory instead of breaking those tests.
    """
    return DocProfile(
        pages=4,
        density_median=1500.0,
        raster_cov=0.0,
        column_score=0.0,
        lang=Lang.EN,
        route=Route.LAYOUT,
        metrics={"density_median": 1500.0, "raster_cov": 0.0},
    )


def test_write_report(tmp_path, profile_stub):
    data = ReportData(profile=profile_stub,
        attempts=[Attempt(1, Route.LAYOUT, False, None, 12.3, 900.0, None)],
        gate=GateReport("ok", True, 0, 2, ""), published=tmp_path / "b.epub",
        quarantine=None, error=None, total_s=20.1)
    md, js = write_report(tmp_path, "book", data)
    assert md.name == "book.report.md" and "layout" in md.read_text().lower()
    assert "Gate: 0 errors / 2 warnings" in md.read_text()
    payload = json.loads(js.read_text())
    assert payload["gate"]["errors"] == 0
    # The gate object always carries a machine-readable verdict (I1).
    assert payload["gate"]["status"] == "ok" and payload["gate"]["ok"] is True
    assert payload["published"].endswith("b.epub")


def test_gate_failed_status_is_recorded(tmp_path, profile_stub):
    """A rejected book says so in both renderings, not just in its counts."""
    data = ReportData(profile=profile_stub, attempts=[],
        gate=GateReport("failed", False, 3, 1, "RSC-002"), published=None,
        quarantine=tmp_path / "q.pdf", error="epubcheck: 3 errors", total_s=5.0)
    md, js = write_report(tmp_path, "book", data)
    assert json.loads(js.read_text())["gate"]["status"] == "failed"
    assert "Gate: 3 errors / 1 warnings" in md.read_text()


def test_gate_unavailable_is_named_with_its_reason(tmp_path, profile_stub):
    """I1: publishing without a gate is never-block policy, but never anonymous.

    A book that shipped unvalidated must be tellable from one that passed, in
    both the markdown line and the JSON field.
    """
    reason = "EPUBCheck jar not found: /opt/epubcheck/epubcheck.jar"
    data = ReportData(profile=profile_stub, attempts=[],
        gate=GateReport("unavailable", reason=reason), published=tmp_path / "b.epub",
        quarantine=None, error=None, total_s=9.9)
    md, js = write_report(tmp_path, "b", data)
    text = md.read_text()
    assert f"Gate: unavailable ({reason})" in text
    assert "Gate: skipped" not in text and "Gate: 0 errors" not in text
    gate = json.loads(js.read_text())["gate"]
    assert gate["status"] == "unavailable" and gate["reason"] == reason
    assert gate["ok"] is None and gate["errors"] is None


def test_gate_defaults_to_skipped(tmp_path):
    """A job rejected before the gate ran reports ``skipped``, not ``unavailable``."""
    data = ReportData(profile=None, attempts=[], gate=None, published=None,
        quarantine=None, error="NotPdfError: no %PDF", total_s=0.1)
    md, js = write_report(tmp_path, "junk", data)
    assert "Gate: skipped" in md.read_text()
    assert json.loads(js.read_text())["gate"]["status"] == "skipped"


def test_gate_skipped_by_switch_shows_its_reason(tmp_path):
    """A deliberately disabled gate names the switch, not a blank ``skipped``."""
    data = ReportData(profile=None, attempts=[],
        gate=GateReport("skipped", reason="disabled via PDF2EPUB_GATE_ENABLED"),
        published=tmp_path / "b.epub", quarantine=None, error=None, total_s=1.0)
    md, js = write_report(tmp_path, "book", data)
    assert "Gate: skipped (disabled via PDF2EPUB_GATE_ENABLED)" in md.read_text()
    assert json.loads(js.read_text())["gate"]["status"] == "skipped"


def test_attempt_warnings_are_rendered_and_serialised(tmp_path, profile_stub):
    """I4: the worker's complaints reach the report, not only the log."""
    data = ReportData(profile=profile_stub,
        attempts=[Attempt(1, Route.TEXT, False, None, 4.0, 800.0, None,
                          ("docling PARTIAL_SUCCESS", "model download retried")),
                  Attempt(2, Route.LAYOUT, False, None, 6.0, 900.0, None)],
        gate=GateReport("ok", True, 0, 0, ""), published=tmp_path / "b.epub",
        quarantine=None, error=None, total_s=10.0)
    md, js = write_report(tmp_path, "b", data)
    text = md.read_text()
    assert "Warnings: docling PARTIAL_SUCCESS" in text
    assert "Warnings: model download retried" in text
    assert text.count("Warnings:") == 2  # the clean attempt adds none
    assert json.loads(js.read_text())["attempts"][0]["warnings"] == [
        "docling PARTIAL_SUCCESS", "model download retried"]
    assert json.loads(js.read_text())["attempts"][1]["warnings"] == []


def test_write_report_for_quarantined_job(tmp_path):
    """A rejected file still gets both report files, with no classification (spec §8)."""
    data = ReportData(profile=None, attempts=[], gate=None, published=None,
        quarantine=tmp_path / "q" / "junk.pdf", error="NotPdfError: no %PDF", total_s=0.4)
    md, js = write_report(tmp_path / "q", "junk", data)
    text = md.read_text()
    assert "rejected before classification" in text
    assert "NotPdfError" in text and "Quarantined" in text
    payload = json.loads(js.read_text())
    assert payload["published"] is None and payload["profile"] is None
    assert payload["error"].startswith("NotPdfError")
    assert payload["gate"]["status"] == "skipped"
