"""Domain models for pdf2epub.

Only ``Route`` is defined here for now so ``config`` can parse it without a
circular import; later tasks extend this module (job states, reports, etc.).
"""

from enum import StrEnum


class Route(StrEnum):
    """Extraction route chosen by the classifier for a given PDF."""

    TEXT = "text"
    LAYOUT = "layout"
    SCAN = "scan"
