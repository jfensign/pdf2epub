"""Per-job conversion report (spec §8).

The report is the job's sidecar — ``<stem>.report.md`` plus a machine-readable
``.json`` twin, written next to the artifact the job produced: beside the
``.epub`` in ``library/`` on success, beside the quarantined ``.pdf`` in
``quarantine/`` otherwise (spec §8). The dataclasses here are produced by
:mod:`pdf2epub.pipeline` and are the schema for the CLI exit codes and the
service's queue transitions.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from pathlib import Path

from pdf2epub.models import DocProfile, Route
from pdf2epub.validate import GateResult

__all__ = ["Attempt", "ReportData", "write_report"]


@dataclass
class Attempt:
    """One extraction attempt, successful or not (spec §8 ``Attempts``)."""

    attempt: int
    route: Route
    force_ocr: bool
    oversample: float | None
    duration_s: float
    chars_per_page: float | None
    error: str | None = None


@dataclass
class ReportData:
    """Everything a report records about one job."""

    profile: DocProfile | None
    attempts: list[Attempt] = field(default_factory=list)
    gate: GateResult | None = None
    published: Path | None = None
    quarantine: Path | None = None
    error: str | None = None
    total_s: float = 0.0


def _fmt(value: object) -> str:
    return "-" if value is None else str(value)


def _classification_lines(data: ReportData) -> list[str]:
    if data.profile is None:
        return ["_", "No profile: the file was rejected before classification._"]
    p = data.profile
    lines = [
        f"- Route: {p.route.value}",
        f"- Language: {p.lang.value}",
        f"- Pages: {p.pages}",
        f"- Force OCR: {data.attempts[0].force_ocr if data.attempts else False}",
        f"- Oversample: {_fmt(data.attempts[0].oversample if data.attempts else None)}",
        "",
        "| metric | value |",
        "| --- | --- |",
    ]
    lines += [f"| {name} | {value} |" for name, value in p.metrics.items()]
    return lines


def _attempt_lines(data: ReportData) -> list[str]:
    if not data.attempts:
        return ["_", "No extraction attempt ran._"]
    lines: list[str] = []
    for a in data.attempts:
        outcome = "ok" if a.error is None else f"error: {a.error}"
        chars = "-" if a.chars_per_page is None else f"{a.chars_per_page:.1f}"
        lines.append(
            f"{a.attempt}. {a.route.value} force_ocr={a.force_ocr} "
            f"oversample={_fmt(a.oversample)} {a.duration_s:.1f}s "
            f"chars/page={chars} -> {outcome}"
        )
    return lines


def _gate_lines(data: ReportData) -> list[str]:
    if data.gate is None:
        return ["Gate: skipped"]
    return [f"Gate: {data.gate.errors} errors / {data.gate.warnings} warnings"]


def _outcome_lines(data: ReportData) -> list[str]:
    if data.published is not None:
        return [f"Published: {data.published}"]
    lines: list[str] = []
    if data.quarantine is not None:
        lines.append(f"Quarantined: {data.quarantine}")
    if data.error is not None:
        lines.append(f"Error: {data.error}")
    return lines or ["Incomplete: no EPUB was published."]


def write_report(out_dir: Path, stem: str, data: ReportData) -> tuple[Path, Path]:
    """Write ``<stem>.report.md`` + ``<stem>.report.json`` into ``out_dir``.

    Returns the two paths. ``out_dir`` is created if missing, and paths are stored
    as strings in the JSON so a report stays readable without the job's workdir.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sections = [
        ("Classification", _classification_lines(data)),
        ("Attempts", _attempt_lines(data)),
        ("Gate", _gate_lines(data)),
        ("Outcome", _outcome_lines(data)),
    ]
    lines = [f"# {stem} — conversion report", ""]
    for title, body in sections:
        lines += [f"## {title}", *body, ""]

    md_path = out_dir / f"{stem}.report.md"
    md_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    payload = dataclasses.asdict(data)
    json_path = out_dir / f"{stem}.report.json"
    json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return md_path, json_path
