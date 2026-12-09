"""Tests for the per-job conversion report (Task 12, spec §8)."""

import json

import pytest

from pdf2epub.models import DocProfile, Lang, Route
from pdf2epub.report import Attempt, ReportData, write_report
from pdf2epub.validate import GateResult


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
        gate=GateResult(True, 0, 2, ""), published=tmp_path / "b.epub",
        quarantine=None, error=None, total_s=20.1)
    md, js = write_report(tmp_path, "book", data)
    assert md.name == "book.report.md" and "layout" in md.read_text().lower()
    assert json.loads(js.read_text())["gate"]["errors"] == 0
    assert json.loads(js.read_text())["published"].endswith("b.epub")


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
