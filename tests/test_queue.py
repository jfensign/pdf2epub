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
    q.enqueue(Path("/x/c.pdf"))
    q.claim_next()
    q2 = Queue(tmp_path / "jobs.sqlite3")
    assert [j.src for j in q2.recover_interrupted()] == [Path("/x/c.pdf")]
    assert q2.recover_interrupted() == []
