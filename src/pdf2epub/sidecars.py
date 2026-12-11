"""Publication sidecars: per-book metadata.json and optional markdown (spec: parity §3)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from pdf2epub.models import DocProfile
from pdf2epub.package import BookMeta


class MarkdownUnavailable(RuntimeError):
    """pandoc is missing; the markdown sidecar is skipped, the conversion is not."""


def html_to_markdown(html_path: Path, out_md: Path) -> None:
    """Convert one final chapter HTML to GitHub-flavored markdown via pandoc."""
    try:
        subprocess.run(
            ["pandoc", "-f", "html", "-t", "gfm", str(html_path), "-o", str(out_md)],
            check=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:  # pandoc absent (host without extras)
        raise MarkdownUnavailable(str(exc)) from exc


def write_sidecars(
    *,
    library: Path,
    stem: str,
    meta: BookMeta,
    profile: DocProfile,
    gate,  # GateReport | None; duck-typed to keep imports light
    epub: Path,
    markdown_src: Path | None,
    llm: dict | None,
) -> list[Path]:
    """Write ``<stem>.metadata.json`` (always) and ``<stem>.md`` (when given).

    Returns the paths written, in that order. Never raises for the .md copy;
    callers treat sidecar loss as non-fatal.
    """
    from pdf2epub.pipeline import sha256_of  # local import avoids a cycle

    payload = {
        "title": meta.title,
        "author": meta.author,
        "lang": meta.lang,
        "profile": profile.route.value,
        "pages": profile.pages,
        "sha256": sha256_of(epub),
        "gate_status": gate.status if gate is not None else None,
        "llm_repair": llm,
    }
    library.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    meta_path = library / f"{stem}.metadata.json"
    meta_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    written.append(meta_path)
    if markdown_src is not None:
        md_path = library / f"{stem}.md"
        shutil.copyfile(markdown_src, md_path)
        written.append(md_path)
    return written
