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

__all__ = ["Attempt", "GateReport", "ReportData", "write_report"]

GATE_OK = "ok"
GATE_FAILED = "failed"
GATE_UNAVAILABLE = "unavailable"
GATE_SKIPPED = "skipped"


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
    # The worker's complaints (docling ``PARTIAL_SUCCESS``, model-download trouble):
    # exit code 0 is not the same as a clean run, so they ride along to the report.
    warnings: tuple[str, ...] = ()


@dataclass
class GateReport:
    """The validation gate as the report records it.

    ``status`` is the honest field, because the absence of a verdict matters:

    * ``"ok"`` / ``"failed"`` — EPUBCheck ran; the counts below are its output.
    * ``"unavailable"`` — the gate could not run (``reason`` says why), so the
      book was published unvalidated. Publishing anyway is policy (never block),
      but a reader of the report must be able to tell that from a pass.
    * ``"skipped"`` — the gate deliberately did not run
      (``PDF2EPUB_GATE_ENABLED=false``, see ``reason``) or no attempt ever
      reached it (e.g. an unreadable file).
    """

    status: str = GATE_SKIPPED
    ok: bool | None = None
    errors: int | None = None
    warnings: int | None = None
    output: str | None = None
    reason: str | None = None


@dataclass
class ReportData:
    """Everything a report records about one job."""

    profile: DocProfile | None
    attempts: list[Attempt] = field(default_factory=list)
    gate: GateReport | None = None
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
        for warning in a.warnings:
            lines.append(f"   Warnings: {warning}")
    return lines


def _gate_lines(data: ReportData) -> list[str]:
    gate = data.gate
    if gate is None or gate.status == GATE_SKIPPED:
        if gate is not None and gate.reason:
            return [f"Gate: skipped ({gate.reason})"]
        return ["Gate: skipped"]
    if gate.status == GATE_UNAVAILABLE:
        return [f"Gate: unavailable ({gate.reason or 'reason unknown'})"]
    return [f"Gate: {gate.errors} errors / {gate.warnings} warnings"]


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
    # ``gate`` is always the GateReport dict, so consumers get a ``status`` on
    # every job instead of having to infer "no gate" from a null field.
    payload["gate"] = dataclasses.asdict(data.gate or GateReport())
    json_path = out_dir / f"{stem}.report.json"
    json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return md_path, json_path
