"""EPUBCheck validation gate (spec §7.5).

The last step before a book reaches the library: pandoc-produced EPUBs reach
readers without a second look, so a book that would render broken must never be
published. ``epubcheck`` shells out to the vendored EPUBCheck jar
(``Config.epubcheck_jar``, ``tools/epubcheck.jar`` by default) with plain
``java -jar`` — EPUBCheck loads its sibling ``tools/lib/*.jar`` itself, so no
classpath assembly is needed here.

Two kinds of failure are deliberately kept apart, because the pipeline has to
react to them differently:

* The *book* is broken → :class:`GateResult` with ``ok=False`` plus error and
  warning counts, which the pipeline answers by retrying and eventually
  quarantining.
* The *tool* could not run (no jar, no ``java``, the JVM died before it could
  report, or it hung) → :class:`GateUnavailable`. A conversion must never be
  blamed for a missing JRE, so there is no ``GateResult`` to inspect in that
  case.

Note that ``errors`` counts EPUBCheck's ``ERROR(`` *and* ``FATAL(`` report
lines. A book with no ``META-INF/container.xml`` is reported as
``FATAL(RSC-002)``, and a gate that answered ``errors=0`` about a book EPUBCheck
could not even open would be worse than useless; the summary line at the end of
the report ("Messages: 1 fatal / 0 errors / …") is not counted as a message.
``ok`` is the exit status, which EPUBCheck sets to non-zero for fatals too.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

JAVA_PROG = "java"
#: EPUBCheck's JVM is slow to start (~8 s) but a book must not hang the queue.
TIMEOUT_SECONDS = 300
#: Every EPUBCheck message starts at column 0 with ``SEVERITY(CODE):``.
_ERRORS_RE = re.compile(r"^(?:FATAL|ERROR)\(", re.MULTILINE)
_WARNINGS_RE = re.compile(r"^WARNING\(", re.MULTILINE)
#: Printed whenever EPUBCheck itself finished a validation, even a failed one.
_REPORT_MARKER = "Messages:"
#: Length bound for the stderr excerpt carried into a GateUnavailable message.
_SNIPPET_CHARS = 500


class GateUnavailable(Exception):
    """EPUBCheck could not run: missing jar, missing java, or no report."""


@dataclass
class GateResult:
    """Verdict for one book: ``ok`` plus the severity counts and raw report."""

    ok: bool
    errors: int
    warnings: int
    output: str


def epubcheck(epub: Path, jar: Path) -> GateResult:
    """Validate ``epub`` with the EPUBCheck jar at ``jar``.

    Args:
        epub: The packaged book, as written by :func:`pdf2epub.package.build_epub`.
        jar: EPUBCheck jar, i.e. :attr:`pdf2epub.config.Config.epubcheck_jar`.

    Returns:
        GateResult: ``ok`` is EPUBCheck's exit status; ``errors`` counts its
            ``FATAL(``/``ERROR(`` lines and ``warnings`` its ``WARNING(`` lines;
            ``output`` is stdout+stderr, for the report file.

    Raises:
        GateUnavailable: ``jar`` is not a file, ``java`` is not on PATH, the run
            exceeded :data:`TIMEOUT_SECONDS`, or it exited non-zero without
            emitting any EPUBCheck report (a JVM that died is not the book's
            fault).
    """
    if not jar.is_file():
        raise GateUnavailable(f"epubcheck jar not found: {jar}")

    command = [JAVA_PROG, "-jar", str(jar), str(epub)]
    try:
        result = subprocess.run(
            command,
            check=False,  # returncode is the verdict, not an exception
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:  # java is a host dependency, not a wheel
        raise GateUnavailable(f"{JAVA_PROG} not found on PATH; install a JRE") from exc
    except subprocess.TimeoutExpired as exc:
        raise GateUnavailable(
            f"epubcheck timed out after {TIMEOUT_SECONDS}s validating {epub}"
        ) from exc

    output = f"{result.stdout or ''}{result.stderr or ''}"
    if result.returncode != 0 and _REPORT_MARKER not in output:
        raise GateUnavailable(
            f"epubcheck exited {result.returncode} without a report: "
            f"{output.strip()[:_SNIPPET_CHARS]}"
        )

    return GateResult(
        ok=result.returncode == 0,
        errors=len(_ERRORS_RE.findall(output)),
        warnings=len(_WARNINGS_RE.findall(output)),
        output=output,
    )
