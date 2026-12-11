"""Environment-driven configuration for pdf2epub.

All paths and tunables come from ``PDF2EPUB_*`` environment variables (plus
``EPUBCHECK_JAR``) so the same code runs on the host venv and inside the
container with bind mounts.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pdf2epub.models import Route

# Repository root of the pdf2epub project: <root>/src/pdf2epub/config.py -> <root>
_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Config:
    """Frozen, resolved configuration for one service process."""

    inbox: Path
    library: Path
    quarantine: Path
    work: Path
    db: Path
    settle_seconds: float = 5.0
    max_attempts: int = 2
    job_timeout_seconds: int = 1800
    ocr_languages: tuple[str, ...] = ("eng", "chi_sim")
    oversample: float = 2.0
    image_max_edge: int = 1600
    image_jpeg_quality: int = 88
    keep_below_kb: int = 100
    chapter_split_kb: int = 120
    device: str = "auto"
    start_page_from: int | None = None
    max_pages_per_book: int | None = None
    epubcheck_jar: Path = _ROOT / "tools" / "epubcheck.jar"
    gate_enabled: bool = True
    css: Path = _ROOT / "reader.css"
    force_route: Route | None = None
    # CLI-only metadata overrides (--title/--author/--lang): deliberately not
    # read from any PDF2EPUB_* key, so they never leak into the watch service.
    title_override: str | None = None
    author_override: str | None = None
    lang_override: str | None = None
    # The .metadata.json sidecar always ships with a published book; the markdown
    # one is opt-in (PDF2EPUB_EMIT_MD) because pandoc's GFM is a lossy view of the book.
    emit_markdown: bool = False
    # LLM repair pass (spec §1): an empty ``llm_base_url`` keeps the pass off, so a
    # container with no model server behaves exactly as it did before this feature.
    llm_base_url: str = ""
    llm_model: str = "default"
    # Sent as ``Authorization: Bearer`` only when set; never logged and never in a report.
    llm_api_key: str = ""
    llm_timeout: int = 120
    llm_max_edits: int = 200
    llm_chunk_chars: int = 48000
    # Vision layout pass (spec §1b): renders source pages and proposes per-page edits.
    llm_layout: bool = False
    # Empty means the vision pass reuses ``llm_model`` (a text-only server, say).
    llm_vision_model: str = ""
    llm_layout_max_pages: int = 12

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        """Build a Config from an environment mapping, applying defaults."""
        inbox = Path(env.get("PDF2EPUB_INBOX", "inbox"))
        library = Path(env.get("PDF2EPUB_LIBRARY", "library"))
        quarantine = Path(env.get("PDF2EPUB_QUARANTINE", "quarantine"))
        work = Path(env.get("PDF2EPUB_WORK", "work"))
        db = Path(env.get("PDF2EPUB_DB", work / "jobs.sqlite3"))

        langs_raw = env.get("PDF2EPUB_OCR_LANGS")
        ocr_languages = (
            tuple(part.strip() for part in langs_raw.split(",") if part.strip())
            if langs_raw is not None
            else ("eng", "chi_sim")
        )

        force_route_raw = env.get("PDF2EPUB_FORCE_ROUTE")
        force_route = Route(force_route_raw) if force_route_raw else None

        start_page_raw = env.get("PDF2EPUB_START_PAGE")
        max_pages_raw = env.get("PDF2EPUB_MAX_PAGES")

        return cls(
            inbox=inbox,
            library=library,
            quarantine=quarantine,
            work=work,
            db=db,
            settle_seconds=float(env.get("PDF2EPUB_SETTLE_SECONDS", 5.0)),
            max_attempts=int(env.get("PDF2EPUB_MAX_ATTEMPTS", 2)),
            job_timeout_seconds=int(env.get("PDF2EPUB_JOB_TIMEOUT", 1800)),
            ocr_languages=ocr_languages,
            oversample=float(env.get("PDF2EPUB_OVERSAMPLE", 2.0)),
            image_max_edge=int(env.get("PDF2EPUB_IMAGE_MAX_EDGE", 1600)),
            image_jpeg_quality=int(env.get("PDF2EPUB_JPEG_QUALITY", 88)),
            keep_below_kb=int(env.get("PDF2EPUB_KEEP_BELOW_KB", 100)),
            chapter_split_kb=int(env.get("PDF2EPUB_CHAPTER_SPLIT_KB", 120)),
            device=env.get("PDF2EPUB_DEVICE", "auto"),
            epubcheck_jar=Path(env.get("EPUBCHECK_JAR", _ROOT / "tools" / "epubcheck.jar")),
            gate_enabled=env.get("PDF2EPUB_GATE_ENABLED", "true").strip().lower()
            not in ("0", "false", "no"),
            css=Path(env.get("PDF2EPUB_CSS", _ROOT / "reader.css")),
            force_route=force_route,
            start_page_from=int(start_page_raw) if start_page_raw else None,
            max_pages_per_book=int(max_pages_raw) if max_pages_raw else None,
            emit_markdown=env.get("PDF2EPUB_EMIT_MD", "").lower() in ("1", "true", "yes"),
            llm_base_url=env.get("PDF2EPUB_LLM_BASE_URL", ""),
            llm_model=env.get("PDF2EPUB_LLM_MODEL", "default"),
            llm_api_key=env.get("PDF2EPUB_LLM_API_KEY", ""),
            llm_timeout=int(env.get("PDF2EPUB_LLM_TIMEOUT", 120)),
            llm_max_edits=int(env.get("PDF2EPUB_LLM_MAX_EDITS", 200)),
            llm_chunk_chars=int(env.get("PDF2EPUB_LLM_CHUNK_CHARS", 48000)),
            llm_layout=env.get("PDF2EPUB_LLM_LAYOUT", "").lower() in ("1", "true", "yes"),
            llm_vision_model=env.get("PDF2EPUB_LLM_VISION_MODEL", ""),
            llm_layout_max_pages=int(env.get("PDF2EPUB_LLM_LAYOUT_MAX_PAGES", 12)),
        )
