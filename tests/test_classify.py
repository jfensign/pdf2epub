"""Tests for the PDF classifier (spec §7.2)."""

from dataclasses import replace

import pytest

from pdf2epub.classify import (
    EncryptedPdfError,
    NotPdfError,
    profile_pdf,
)
from pdf2epub.models import Lang, Route


def test_text_pdf_routes_text(make_text_pdf, cfg, tmp_path):
    p = make_text_pdf(tmp_path / "t.pdf")
    prof = profile_pdf(p, cfg)
    assert prof.route is Route.TEXT and prof.pages == 4
    assert prof.lang is Lang.EN


def test_twocol_routes_layout(make_twocol_pdf, cfg, tmp_path):
    prof = profile_pdf(make_twocol_pdf(tmp_path / "tc.pdf"), cfg)
    assert prof.route is Route.LAYOUT


def test_scan_routes_scan(make_scan_pdf, cfg, tmp_path):
    prof = profile_pdf(make_scan_pdf(tmp_path / "s.pdf"), cfg)
    assert prof.route is Route.SCAN


def test_zh_lang(make_zh_pdf, cfg, tmp_path):
    prof = profile_pdf(make_zh_pdf(tmp_path / "z.pdf"), cfg)
    assert prof.lang is Lang.ZH


def test_force_route(make_text_pdf, cfg, tmp_path):
    forced = replace(cfg, force_route=Route.LAYOUT)
    prof = profile_pdf(make_text_pdf(tmp_path / "f.pdf"), forced)
    assert prof.route is Route.LAYOUT


def test_encrypted_raises(make_encrypted_pdf, cfg, tmp_path):
    with pytest.raises(EncryptedPdfError):
        profile_pdf(make_encrypted_pdf(tmp_path / "e.pdf"), cfg)


def test_not_pdf_raises(tmp_path, cfg):
    bad = tmp_path / "x.pdf"
    bad.write_bytes(b"not a pdf at all")
    with pytest.raises(NotPdfError):
        profile_pdf(bad, cfg)
