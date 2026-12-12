"""Watch-folder service: settlement sweep and job drain (Task 14)."""

from __future__ import annotations

import pytest

from pdf2epub.pipeline import ConvertResult
from pdf2epub.queue import Queue
from pdf2epub.service import Service


def test_settle_window(tmp_cfg):                       # half-written file not enqueued
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(True, None, [], None))
    f = tmp_cfg.inbox / "a.pdf"
    f.write_bytes(b"x")
    f = tmp_cfg.inbox / "a.pdf"
    f.write_bytes(b"x")
    t0 = 1000.0
    assert svc.sweep_settled(now=t0) == 0              # first sighting
    assert svc.sweep_settled(now=t0 + 3) == 0          # not settled yet (settle_seconds=5)
    assert svc.sweep_settled(now=t0 + 6) == 1 and q.pending_count() == 1


def test_process_one_lifecycle(tmp_cfg, monkeypatch):
    q = Queue(tmp_cfg.db, max_attempts=2)
    q.enqueue(tmp_cfg.inbox / "b.pdf")
    fails = {"n": 0}

    def bad(src, cfg):
        fails["n"] += 1
        return ConvertResult(False, None, [], None)

    svc = Service(tmp_cfg, q, convert=bad)
    assert svc.process_one() is True                   # attempt1 -> pending again
    assert svc.process_one() is True                   # attempt2 -> failed final
    assert q.pending_count() == 0 and svc.process_one() is False


def test_startup_recovery(tmp_cfg):
    q = Queue(tmp_cfg.db)
    (tmp_cfg.inbox / "c.pdf").write_bytes(b"whole file")  # the service only
    q.enqueue(tmp_cfg.inbox / "c.pdf")                    # ever sees real files
    q.claim_next()
    q2 = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q2, convert=lambda s, c: ConvertResult(True, None, [], None))
    svc.startup()
    assert svc.process_one() is True                   # crashed job reprocessed


def test_ignored_names(tmp_cfg):
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q)
    (tmp_cfg.inbox / ".hidden.pdf").write_bytes(b"x")
    (tmp_cfg.inbox / "part.pdf.part").write_bytes(b"x")
    svc.sweep_settled(now=1000.0)
    assert svc.sweep_settled(now=2000.0) == 0


# --- contract pins beyond the four plan tests ---------------------------------


def test_suffix_is_case_insensitive(tmp_cfg):
    """``REPORT.PDF`` is a PDF as far as the sweep cares."""
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(True, None, [], None))
    (tmp_cfg.inbox / "UPPER.PDF").write_bytes(b"x")
    assert svc.sweep_settled(now=1000.0) == 0
    assert svc.sweep_settled(now=2000.0) == 1
    assert q.pending_count() == 1


def test_vanished_file_is_dropped(tmp_cfg):
    """A file deleted before it settles stops being tracked."""
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(True, None, [], None))
    gone = tmp_cfg.inbox / "gone.pdf"
    gone.write_bytes(b"x")
    assert svc.sweep_settled(now=1000.0) == 0
    gone.unlink()
    assert svc.sweep_settled(now=2000.0) == 0
    assert svc._seen == {}
    assert q.pending_count() == 0


def test_growing_file_restarts_the_window(tmp_cfg):
    """Changing ``(size, mtime)`` restarts the settle window."""
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(True, None, [], None))
    f = tmp_cfg.inbox / "growing.pdf"
    f.write_bytes(b"x")
    assert svc.sweep_settled(now=1000.0) == 0
    f.write_bytes(b"xx")
    assert svc.sweep_settled(now=1006.0) == 0          # window restarted, not elapsed
    assert svc.sweep_settled(now=1012.0) == 1


def test_already_queued_file_is_not_counted_twice(tmp_cfg):
    """Later sweeps still see the settled file, but the queue holds one job."""
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(True, None, [], None))
    (tmp_cfg.inbox / "dup.pdf").write_bytes(b"x")
    svc.sweep_settled(now=1000.0)
    assert svc.sweep_settled(now=1006.0) == 1
    assert svc.sweep_settled(now=1012.0) == 0 and q.pending_count() == 1


def test_process_one_records_an_error(tmp_cfg):
    """A failed attempt stores a non-empty reason on the job."""
    q = Queue(tmp_cfg.db, max_attempts=3)
    job = q.enqueue(tmp_cfg.inbox / "d.pdf")
    assert job is not None
    svc = Service(tmp_cfg, q, convert=lambda s, c: ConvertResult(False, None, [], None))
    assert svc.process_one() is True
    assert q._get(job.id).error


def test_error_message_names_both_the_failure_and_the_copy(tmp_cfg):
    """N1: when a job both failed and quarantined, the queue row says both.

    The queue row is the only place an operator reads failures, and the two halves
    answer different questions: why the book failed, and where the bytes went.
    """
    q = Queue(tmp_cfg.db, max_attempts=1)
    job = q.enqueue(tmp_cfg.inbox / "junk.pdf")
    assert job is not None
    copy = tmp_cfg.quarantine / "junk-1a2b3c4d.pdf"
    copy.write_bytes(b"not a pdf")
    result = ConvertResult(
        False, None, [], copy, "NotPdfError: no %PDF header in the first 1024 bytes"
    )
    svc = Service(tmp_cfg, q, convert=lambda s, c: result)
    assert svc.process_one() is True
    assert q._get(job.id).error == (
        "NotPdfError: no %PDF header in the first 1024 bytes"
        " (quarantined as junk-1a2b3c4d.pdf)"
    )


def test_process_one_survives_a_raising_convert(tmp_cfg):
    """An unexpected exception is a failed job, not a crashed service or a stuck job."""
    q = Queue(tmp_cfg.db, max_attempts=1)
    q.enqueue(tmp_cfg.inbox / "e.pdf")

    def boom(src, cfg):
        raise RuntimeError("worker died")

    svc = Service(tmp_cfg, q, convert=boom)
    assert svc.process_one() is True
    assert q.pending_count() == 0                      # claimed, then failed for good


# --- review follow-ups (Task 14 rework) ---------------------------------------


def test_failed_file_is_not_requeued_while_unchanged(tmp_cfg):
    """C1: a settled file is enqueued once per (size, mtime) stamp, even after FAILED.

    Without this guard ``Queue.enqueue`` resurrects the FAILED row on every
    sweep, so one permanently corrupt PDF hot-loops the worker forever and
    ``max_attempts`` is never respected.
    """
    q = Queue(tmp_cfg.db, max_attempts=1)
    calls = {"n": 0}

    def bad(src, cfg):
        calls["n"] += 1
        return ConvertResult(False, None, [], None)

    svc = Service(tmp_cfg, q, convert=bad)
    (tmp_cfg.inbox / "bad.pdf").write_bytes(b"x")
    assert svc.sweep_settled(now=1000.0) == 0          # first sighting
    assert svc.sweep_settled(now=1006.0) == 1          # settled -> enqueued
    assert svc.drain() == 1                            # attempt -> FAILED
    assert svc.sweep_settled(now=2000.0) == 0          # same stamp -> no re-enqueue
    assert q.pending_count() == 0
    assert svc.drain() == 0
    assert calls["n"] == 1                             # convert ran exactly once
    # A genuine re-drop changes the stamp and earns a fresh retry budget.
    (tmp_cfg.inbox / "bad.pdf").write_bytes(b"yy")
    assert svc.sweep_settled(now=3000.0) == 0          # new stamp, first sighting
    assert svc.sweep_settled(now=3006.0) == 1
    assert q.pending_count() == 1


class _FakeWatch:
    """Stand-in for a watchdog ``Observer`` recording shutdown calls."""

    def __init__(self) -> None:
        self.stopped = False
        self.joined = False

    def stop(self) -> None:
        self.stopped = True

    def join(self, timeout: float | None = None) -> None:
        self.joined = True


def test_run_forever_survives_loop_errors_and_shuts_down(tmp_cfg, monkeypatch):
    """I2/I4: startup runs once, a loop error does not kill the service, and the
    observer is stopped and joined on exit."""
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q)
    calls = {"startup": 0, "sweep": 0}
    fake = _FakeWatch()

    def fake_startup() -> None:
        calls["startup"] += 1

    def flaky_sweep(now: float | None = None) -> int:
        calls["sweep"] += 1
        if calls["sweep"] == 1:
            raise RuntimeError("sqlite hiccup")        # must be logged, not fatal
        raise KeyboardInterrupt                        # end the loop for the test

    monkeypatch.setattr(svc, "startup", fake_startup)
    monkeypatch.setattr(svc, "_start_observer", lambda: fake)
    monkeypatch.setattr(svc, "sweep_settled", flaky_sweep)
    with pytest.raises(KeyboardInterrupt):
        svc.run_forever(poll_seconds=0.001)
    assert calls["startup"] == 1                       # startup-once semantics
    assert calls["sweep"] == 2                         # loop survived the first error
    assert fake.stopped and fake.joined                # finally-branch cleanup ran


def test_start_observer_returns_none_without_watchdog(tmp_cfg, monkeypatch):
    """I2: a missing watchdog degrades to polling, never an ImportError."""

    def no_watchdog(name: str, package: str | None = None):
        raise ImportError(name)

    monkeypatch.setattr("importlib.import_module", no_watchdog)
    q = Queue(tmp_cfg.db)
    svc = Service(tmp_cfg, q)
    assert svc._start_observer() is None
