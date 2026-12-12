"""SQLite-backed job queue for the pdf2epub watch-folder service.

A single ``jobs`` table holds the conversion backlog. The connection is
opened with ``check_same_thread=False`` and every write is guarded by a
``threading.Lock`` so the watcher thread and the worker loop can share one
``Queue`` instance.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from pdf2epub.models import Job, JobState


class Queue:
    """FIFO conversion-job queue persisted in SQLite."""

    def __init__(self, db_path: Path, max_attempts: int = 2):
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._lock = threading.Lock()
        self._max_attempts = max_attempts
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    src TEXT UNIQUE NOT NULL,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            self._conn.commit()

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        return Job(
            id=row[0],
            src=Path(row[1]),
            state=JobState(row[2]),
            attempts=row[3],
            error=row[4],
        )

    def _get(self, job_id: int) -> Job:
        cur = self._conn.execute(
            "SELECT id, src, state, attempts, error FROM jobs WHERE id = ?",
            (job_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._row_to_job(row)

    def enqueue(self, src: Path) -> Job | None:
        """Insert ``src`` as pending; None if it is already active or done.

        A previously ``failed`` row for the same source is reset to
        ``pending`` with its ``attempts`` counter back to 0 and its ``error``
        cleared, so re-dropping a file gives it a fresh retry budget.
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, state FROM jobs WHERE src = ?", (str(src),)
            )
            row = cur.fetchone()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO jobs (src, state) VALUES (?, ?)",
                    (str(src), JobState.PENDING.value),
                )
                self._conn.commit()
                job_id = cur.lastrowid
                if job_id is None:  # pragma: no cover - sqlite3 always sets it
                    raise sqlite3.DatabaseError("enqueue: missing lastrowid")
                return self._get(job_id)
            job_id, state = row
            if JobState(state) is JobState.FAILED:
                self._conn.execute(
                    "UPDATE jobs SET state = ?, attempts = 0, error = NULL"
                    " WHERE id = ?",
                    (JobState.PENDING.value, job_id),
                )
                self._conn.commit()
                return self._get(job_id)
            return None

    def claim_next(self) -> Job | None:
        """Atomically move the oldest pending job to running and return it."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT id FROM jobs WHERE state = ? ORDER BY id LIMIT 1",
                (JobState.PENDING.value,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            job_id = row[0]
            self._conn.execute(
                "UPDATE jobs SET state = ? WHERE id = ?",
                (JobState.RUNNING.value, job_id),
            )
            self._conn.commit()
            return self._get(job_id)

    def complete(self, job_id: int) -> None:
        """Mark ``job_id`` done."""
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET state = ? WHERE id = ?",
                (JobState.DONE.value, job_id),
            )
            self._conn.commit()

    def fail(self, job_id: int, error: str) -> JobState:
        """Record a failed attempt; requeue while attempts remain.

        Raises ``KeyError`` if ``job_id`` is not in the queue.
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT attempts FROM jobs WHERE id = ?", (job_id,)
            )
            row = cur.fetchone()
            if row is None:
                raise KeyError(job_id)
            attempts = row[0] + 1
            state = (
                JobState.PENDING
                if attempts < self._max_attempts
                else JobState.FAILED
            )
            self._conn.execute(
                "UPDATE jobs SET attempts = ?, state = ?, error = ? WHERE id = ?",
                (attempts, state.value, error, job_id),
            )
            self._conn.commit()
            return state

    def recover_interrupted(self) -> list[Job]:
        """Reset every running job to pending (crash recovery) and return them.

        The watch service leaves finished sources in ``inbox/``, so a job
        killed while running (host reboot) would otherwise reconvert a book
        that already sits published in ``library/``. A running row whose
        output is already published is completed instead of requeued, and
        the publication must be at least as new as the job row itself (a
        republished, newer file means the running job is converting fresh
        bytes and keeps its slot).
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, src, state, attempts, error, created_at"
                " FROM jobs WHERE state = ? ORDER BY id",
                (JobState.RUNNING.value,),
            )
            jobs = []
            for row in cur.fetchall():
                job_created = self._epoch(row[5])
                published = self._published_at(Path(row[1]))
                if published is not None and job_created is not None and (
                    published >= job_created
                ):
                    self._conn.execute(
                        "UPDATE jobs SET state = ? WHERE id = ?",
                        (JobState.DONE.value, row[0]),
                    )
                    continue
                jobs.append(self._row_to_job(row))
            if jobs:
                self._conn.executemany(
                    "UPDATE jobs SET state = ? WHERE id = ?",
                    [(JobState.PENDING.value, job.id) for job in jobs],
                )
            self._conn.commit()
            return jobs

    @staticmethod
    def _published_at(src: Path) -> int | None:
        """mtime of the published epub for ``src``, or None if unpublished.

        Import-local to avoid a package cycle. The publish identity is
        ``pipeline.publish_name(src)`` in ``src.parent.parent /library`` (the
        configured ``cfg.library`` in practice; derived here to keep the queue
        free of Config plumbing).
        """
        try:
            from pdf2epub.pipeline import publish_name
        except ImportError:  # pragma: no cover - pipeline always ships
            return None
        candidate = src.parent.parent / "library" / publish_name(src)
        try:
            return int(candidate.stat().st_mtime)
        except OSError:
            return None

    @staticmethod
    def _epoch(sqlite_text: str | None) -> int | None:
        """Whole-second UTC epoch of a SQLite ``datetime('now')`` text value."""
        if not sqlite_text:
            return None
        try:
            return int(
                datetime.strptime(sqlite_text, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc
                ).timestamp()
            )
        except ValueError:
            return None

    def pending_count(self) -> int:
        """Number of jobs currently waiting to be claimed."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE state = ?",
                (JobState.PENDING.value,),
            )
            return cur.fetchone()[0]
