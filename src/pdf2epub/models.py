"""Domain models for pdf2epub.

Only ``Route`` is defined here for now so ``config`` can parse it without a
circular import; later tasks extend this module (job states, reports, etc.).
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Route(StrEnum):
    """Extraction route chosen by the classifier for a given PDF."""

    TEXT = "text"
    LAYOUT = "layout"
    SCAN = "scan"


class JobState(StrEnum):
    """Lifecycle state of a conversion job in the SQLite queue."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Lang(StrEnum):
    """Dominant language of a document, as classified by the profiler."""

    EN = "en"
    ZH = "zh"
    MIXED = "mixed"
    OTHER = "other"


@dataclass
class Job:
    """One queued conversion job as stored in the queue database."""

    id: int
    src: Path
    state: JobState
    attempts: int
    error: str | None = None


@dataclass
class DocProfile:
    """Classification profile produced by the PDF profiler (spec §5)."""

    pages: int
    density_median: float
    raster_cov: float
    column_score: float
    lang: Lang
    route: Route
    metrics: dict[str, float]
