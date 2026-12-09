"""Watch-folder service: settle inbox PDFs, then drain the conversion queue.

A file that is still being copied keeps growing, so it must not be converted
half-written: :meth:`Service.sweep_settled` only enqueues a PDF once its
``(size, mtime)`` has been unchanged for ``cfg.settle_seconds``. The watchdog
observer is a nicety — it only wakes the poll loop early — so a machine without
``watchdog`` installed still works by polling alone.

Retries compound across two layers, and the product is what an operator sees:
:class:`pdf2epub.queue.Queue` re-queues a failed job up to its own
``max_attempts``, and each attempt calls :func:`convert_file`, which internally
escalates routes up to ``cfg.max_attempts`` before quarantining. A file can
therefore be converted up to ``queue.max_attempts * cfg.max_attempts`` times
before its job lands in ``FAILED`` — pick both knobs with that product in mind.
A settled file is enqueued at most once per ``(size, mtime)`` stamp, so a
FAILED job is only retried when the file genuinely changes or is re-dropped.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from pdf2epub.config import Config
from pdf2epub.pipeline import ConvertResult, convert_file
from pdf2epub.queue import Queue

log = logging.getLogger("pdf2epub.service")

PDF_SUFFIX = ".pdf"
PART_SUFFIX = ".part"

__all__ = ["Service"]


class _Watch(Protocol):
    """The two methods the service needs from a watchdog ``Observer``."""

    def stop(self) -> None: ...

    def join(self, timeout: float | None = ...) -> None: ...


class Service:
    """Convert every settled PDF in ``cfg.inbox``, one queue job at a time."""

    def __init__(
        self,
        cfg: Config,
        queue: Queue,
        convert: Callable[[Path, Config], ConvertResult] = convert_file,
    ) -> None:
        self.cfg = cfg
        self.queue = queue
        self._convert = convert
        # path -> (size, mtime, sweep clock reading when that stamp was first
        # seen, whether that stamp was already enqueued). The stamp detects
        # *change*; the reading is measured on the sweep clock, so tests advance
        # time with ``sweep_settled(now=...)`` instead of sleeping.
        self._seen: dict[Path, tuple] = {}
        # Set by the observer so an arriving file is picked up before the next poll.
        self._wake_event = threading.Event()

    # --- settlement sweep ----------------------------------------------------

    def _candidates(self) -> list[Path]:
        """Inbox PDFs worth watching; hidden and partial files are ignored."""
        inbox = self.cfg.inbox
        if not inbox.is_dir():
            return []
        paths: list[Path] = []
        for path in sorted(inbox.iterdir()):
            if not path.is_file():
                continue
            if path.name.startswith(".") or path.name.endswith(PART_SUFFIX):
                continue
            if path.suffix.lower() != PDF_SUFFIX:
                continue
            paths.append(path)
        return paths

    def sweep_settled(self, now: float | None = None) -> int:
        """Enqueue inbox PDFs that stopped changing; return how many are new jobs.

        Every pass re-stamps each candidate. A file whose ``(size, mtime)`` differs
        from the previous pass restarts its settle window, so a slow copy is never
        picked up mid-write; a file that vanished is dropped from the dict.

        Each ``(size, mtime)`` stamp is enqueued at most once. Without that
        guard, :meth:`Queue.enqueue` would reset a ``FAILED`` row to pending on
        every sweep, so one permanently corrupt PDF would hot-loop the worker
        forever and ``max_attempts`` would never apply. Genuine re-drops still
        work: a replaced file changes the stamp, and a delete-then-redrop
        leaves ``_seen`` and returns as a first sighting.
        """
        current = time.time() if now is None else now
        seen: dict[Path, tuple] = {}
        enqueued = 0
        for path in self._candidates():
            try:
                stat = path.stat()
            except OSError:  # vanished between listing and stat
                continue
            stamp = (stat.st_size, stat.st_mtime)
            previous = self._seen.get(path)
            if previous is None or previous[:2] != stamp:
                # First sighting, or still writing; no verdict for this stamp yet.
                seen[path] = (*stamp, current, False)
                continue
            if current - previous[2] < self.cfg.settle_seconds:
                seen[path] = previous  # unchanged, but not settled yet
                continue
            if previous[3]:
                seen[path] = previous  # this exact stamp was already enqueued
                continue
            seen[path] = (*stamp, previous[2], True)  # keep the settle-window start
            if self.queue.enqueue(path) is not None:
                enqueued += 1
                log.info("settled: enqueued %s", path.name)
        # Whatever is no longer listed was moved, renamed, or deleted.
        self._seen = seen
        return enqueued

    # --- job drain -----------------------------------------------------------

    def process_one(self) -> bool:
        """Claim one job and convert it; False when nothing is pending.

        A conversion that raises is recorded as a failure rather than allowed to
        take the service down with its job stuck in ``running``.
        """
        job = self.queue.claim_next()
        if job is None:
            return False
        try:
            result = self._convert(job.src, self.cfg)
        except Exception as exc:  # one bad job must not kill the loop
            log.exception("%s: conversion raised", job.src)
            self.queue.fail(job.id, f"{type(exc).__name__}: {exc}")
            return True
        if result.ok:
            self.queue.complete(job.id)
            log.info("%s: done", job.src.name)
        else:
            summary = _error_summary(result)
            self.queue.fail(job.id, summary)
            log.warning("%s: failed (%s)", job.src.name, summary)
        return True

    def drain(self) -> int:
        """Process queued jobs until none is pending; return how many ran."""
        count = 0
        while self.process_one():
            count += 1
        return count

    # --- lifecycle -----------------------------------------------------------

    def startup(self) -> None:
        """Put jobs interrupted by a previous crash back at the end of the line."""
        jobs = self.queue.recover_interrupted()
        if jobs:
            log.info("recovered %d interrupted job(s)", len(jobs))

    def run_forever(self, poll_seconds: float = 1.0) -> None:
        """Watch ``cfg.inbox`` and convert until interrupted."""
        self.startup()
        observer = self._start_observer()
        try:
            while True:
                try:
                    self.sweep_settled()
                    self.drain()
                except Exception:  # a queue or sqlite hiccup must not kill the loop
                    log.exception("watch loop error; continuing after next poll")
                self._wake_event.wait(poll_seconds)
                self._wake_event.clear()
        finally:
            if observer is not None:
                observer.stop()
                observer.join(timeout=5.0)

    def _start_observer(self) -> _Watch | None:
        """Watch ``cfg.inbox`` so events can wake the loop early.

        Returns None — poll-only — when watchdog is missing or the watch cannot be
        established. The sweep re-stats the inbox on every pass, so the observer
        costs nothing when it is absent and never carries correctness.
        """
        # Imported by name: watchdog is an optional dependency, and polling alone
        # is correct, so its absence is a warning rather than an ImportError.
        try:
            events = importlib.import_module("watchdog.events")
            observers = importlib.import_module("watchdog.observers")
        except ImportError as exc:
            log.warning("watchdog unavailable (%s); polling only", exc)
            return None

        wake = self._wake_event

        class _Waker(events.FileSystemEventHandler):
            def on_any_event(self, event) -> None:
                if not event.is_directory:
                    wake.set()

        try:
            observer = observers.Observer()
            observer.schedule(_Waker(), str(self.cfg.inbox), recursive=False)
            observer.start()
        except (OSError, RuntimeError) as exc:  # polling covers the same ground
            log.warning("cannot watch %s (%s); polling only", self.cfg.inbox, exc)
            return None
        return observer


def _error_summary(result: ConvertResult) -> str:
    """One-line failure reason for the queue, from what a result points at.

    A failing :func:`convert_file` carries the real reason in ``result.error``
    (e.g. the quarantine reason); older or foreign results may not, so the
    artefact names — the quarantine copy and report sidecars an operator can
    find on disk — are the fallback.
    """
    if result.error:
        if result.quarantine is not None:
            # Both halves matter: why it failed and where the copy landed, so the
            # queue row alone is enough to go look at the file.
            return f"{result.error} (quarantined as {result.quarantine.name})"
        return result.error
    if result.quarantine is not None:
        return f"quarantined as {result.quarantine.name}"
    if result.reports:
        return f"failed; report {result.reports[-1].name}"
    return "conversion failed with no artefacts"
