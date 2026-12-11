from pathlib import Path

from pdf2epub.config import Config
from pdf2epub.models import Route


def test_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PDF2EPUB_INBOX", raising=False)
    cfg = Config.from_env({})
    assert cfg.settle_seconds == 5.0
    assert cfg.max_attempts == 2
    assert cfg.keep_below_kb == 100
    assert cfg.ocr_languages == ("eng", "chi_sim")
    assert cfg.force_route is None
    # A container without a GPU must still boot: "auto" defers to resolve_device.
    assert cfg.device == "auto"
    # Watch mode converts whole books unless a page window is configured.
    assert cfg.start_page_from is None and cfg.max_pages_per_book is None


def test_env_overrides(tmp_path):
    cfg = Config.from_env({
        "PDF2EPUB_INBOX": "/in", "PDF2EPUB_LIBRARY": "/lib",
        "PDF2EPUB_QUARANTINE": "/q", "PDF2EPUB_WORK": "/w",
        "EPUBCHECK_JAR": "/opt/epubcheck.jar", "PDF2EPUB_CSS": "/opt/r.css",
        "PDF2EPUB_OCR_LANGS": "deu,eng", "PDF2EPUB_FORCE_ROUTE": "layout",
        "PDF2EPUB_JOB_TIMEOUT": "60", "PDF2EPUB_KEEP_BELOW_KB": "42",
        "PDF2EPUB_DEVICE": "cuda",
        "PDF2EPUB_START_PAGE": "11", "PDF2EPUB_MAX_PAGES": "300",
    })
    assert cfg.start_page_from == 11 and cfg.max_pages_per_book == 300
    assert cfg.inbox == Path("/in")
    assert cfg.ocr_languages == ("deu", "eng")
    assert cfg.keep_below_kb == 42
    assert cfg.force_route is Route.LAYOUT
    assert cfg.job_timeout_seconds == 60
    assert cfg.device == "cuda"


def test_emit_markdown_env(tmp_path):
    """``PDF2EPUB_EMIT_MD`` opts into the markdown sidecar; the default is off."""
    inbox = {"PDF2EPUB_INBOX": str(tmp_path / "i")}
    assert Config.from_env(inbox).emit_markdown is False
    assert Config.from_env({**inbox, "PDF2EPUB_EMIT_MD": "1"}).emit_markdown is True


def test_overrides_are_cli_only(tmp_path, monkeypatch):
    """Metadata overrides are CLI-only: no ``PDF2EPUB_*`` env key may feed them."""
    monkeypatch.setenv("PDF2EPUB_TITLE", "noise")  # env must NOT feed overrides
    monkeypatch.setenv("PDF2EPUB_AUTHOR", "noise")
    monkeypatch.setenv("PDF2EPUB_LANG", "noise")
    cfg = Config.from_env({"PDF2EPUB_INBOX": str(tmp_path / "i")})
    assert cfg.title_override is None
    assert cfg.author_override is None
    assert cfg.lang_override is None
