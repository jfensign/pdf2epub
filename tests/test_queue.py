"""Tests for the SQLite job queue and its domain models."""

from pathlib import Path

import pytest

from pdf2epub.models import JobState
from pdf2epub.queue import Queue


def test_lifecycle(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3")
    j = q.enqueue(Path("/x/a.pdf"))
    assert j is not None
    assert q.enqueue(Path("/x/a.pdf")) is None          # dedupe while pending
    claimed = q.claim_next()
    assert claimed is not None
    assert claimed.id == j.id and claimed.state is JobState.RUNNING
    assert q.claim_next() is None                        # nothing else
    q.complete(j.id)
    assert q.enqueue(Path("/x/a.pdf")) is None           # done = never requeue


def test_fail_then_fail_final(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3", max_attempts=2)
    j = q.enqueue(Path("/x/b.pdf"))
    assert j is not None
    q.claim_next()
    assert q.fail(j.id, "boom") is JobState.PENDING      # attempt 1 of 2
    q.claim_next()
    assert q.fail(j.id, "boom2") is JobState.FAILED      # attempt 2 final
    requeued = q.enqueue(Path("/x/b.pdf"))               # failed row resets to pending
    assert requeued is not None and requeued.id == j.id


def test_enqueue_resets_failed_row(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3", max_attempts=2)
    j = q.enqueue(Path("/x/b.pdf"))
    assert j is not None
    q.claim_next()
    assert q.fail(j.id, "boom") is JobState.PENDING      # attempt 1 of 2
    q.claim_next()
    assert q.fail(j.id, "boom2") is JobState.FAILED      # attempt 2 final

    requeued = q.enqueue(Path("/x/b.pdf"))               # re-drop quarantined file
    assert requeued is not None and requeued.id == j.id
    row = q._get(j.id)
    assert row.state is JobState.PENDING
    assert row.attempts == 0                             # full retry budget restored
    assert row.error is None                             # stale error cleared


def test_fail_unknown_job_raises_keyerror(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3")
    with pytest.raises(KeyError):
        q.fail(999, "no such job")


def test_recover_interrupted(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3")
    src = tmp_path / "a.pdf"
    src.write_bytes(b"whole file")
    q.enqueue(src)
    q.claim_next()
    q2 = Queue(tmp_path / "jobs.sqlite3")
    assert [j.src for j in q2.recover_interrupted()] == [src]
    assert q2.recover_interrupted() == []


def _published(q_db_dir, src, *, mtime_offset=0):
    """Create the library epub ``publish_name`` would have written for ``src``."""
    import os
    import time

    from pdf2epub.pipeline import publish_name

    library = src.parent.parent / "library"
    library.mkdir(parents=True, exist_ok=True)
    epub = library / publish_name(src)
    epub.write_bytes(b"PK fake epub")
    stamp = time.time() + mtime_offset
    os.utime(epub, (stamp, stamp))
    return epub


def test_recover_interrupted_skips_already_published_source(tmp_path):
    """Crash recovery must not reconvert a book already sitting in library/.

    The service leaves finished sources in inbox/, so a job killed while
    'running' (host reboot) would, on restart, re-run the whole conversion
    for a book whose epub is already published. When the published file is
    at least as new as the job row, the row is completed, not requeued.
    """
    q = Queue(tmp_path / "jobs.sqlite3")
    src = tmp_path / "inbox" / "book.pdf"
    src.parent.mkdir()
    src.write_bytes(b"whole file")
    q.enqueue(src)
    running = q.claim_next()
    assert running is not None
    _published(tmp_path, src)  # published after the row was created
    q2 = Queue(tmp_path / "jobs.sqlite3")
    assert q2.recover_interrupted() == []
    assert q2._get(running.id).state is JobState.DONE


def test_recover_interrupted_requeues_when_publication_is_stale(tmp_path):
    """A publication older than the job row means fresh bytes: requeue.

    A re-dropped (replaced) source file starts a genuine new conversion; its
    epub is still the one from the earlier run, so the running row keeps its
    recovery slot instead of being marked done.
    """
    q = Queue(tmp_path / "jobs.sqlite3")
    src = tmp_path / "inbox" / "book.pdf"
    src.parent.mkdir()
    src.write_bytes(b"whole file")
    job = q.enqueue(src)
    assert job is not None
    _published(tmp_path, src, mtime_offset=-7200)  # published 2h ago...
    q._conn.execute(
        "UPDATE jobs SET created_at = datetime('now', '+1 hour')"
    )  # ...but the row is stamped later than it
    q.claim_next()
    q2 = Queue(tmp_path / "jobs.sqlite3")
    recovered = q2.recover_interrupted()
    assert [j.id for j in recovered] == [job.id]
    assert q2._get(job.id).state is JobState.PENDING


def test_recover_interrupted_requeues_when_unpublished(tmp_path):
    """No epub in library/ -> ordinary crash recovery, unchanged behaviour."""
    q = Queue(tmp_path / "jobs.sqlite3")
    src = tmp_path / "inbox" / "book.pdf"
    src.parent.mkdir()
    src.write_bytes(b"whole file")
    job = q.enqueue(src)
    assert job is not None
    q.claim_next()
    q2 = Queue(tmp_path / "jobs.sqlite3")
    assert [j.id for j in q2.recover_interrupted()] == [job.id]
