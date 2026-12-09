"""Tests for the SQLite job queue and its domain models."""

from pathlib import Path

from pdf2epub.models import JobState
from pdf2epub.queue import Queue


def test_lifecycle(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3")
    j = q.enqueue(Path("/x/a.pdf"))
    assert q.enqueue(Path("/x/a.pdf")) is None          # dedupe while pending
    claimed = q.claim_next()
    assert claimed.id == j.id and claimed.state is JobState.RUNNING
    assert q.claim_next() is None                        # nothing else
    q.complete(j.id)
    assert q.enqueue(Path("/x/a.pdf")) is None           # done = never requeue


def test_fail_then_fail_final(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3", max_attempts=2)
    j = q.enqueue(Path("/x/b.pdf"))
    q.claim_next()
    assert q.fail(j.id, "boom") is JobState.PENDING      # attempt 1 of 2
    q.claim_next()
    assert q.fail(j.id, "boom2") is JobState.FAILED      # attempt 2 final
    assert q.enqueue(Path("/x/b.pdf")).id == j.id        # failed row resets to pending


def test_recover_interrupted(tmp_path):
    q = Queue(tmp_path / "jobs.sqlite3")
    q.enqueue(Path("/x/c.pdf"))
    q.claim_next()
    q2 = Queue(tmp_path / "jobs.sqlite3")
    assert [j.src for j in q2.recover_interrupted()] == [Path("/x/c.pdf")]
    assert q2.recover_interrupted() == []
