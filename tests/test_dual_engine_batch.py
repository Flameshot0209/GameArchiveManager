"""Bounded synchronous reviewed dispatch: generated files and temporary stores only."""
import pytest

from game_archive_manager.library.dual_engine_batch import run_reviewed_batch
from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from test_dual_engine_lifetime_gate import dual
from test_dual_engine_planner import plan, request
from test_dual_engine_synthetic_extraction import prepare, DOWNLOAD_BYTES
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import B


def execute(dual, journal, workers, **kwargs):
    return run_reviewed_batch(dual, plan(journal), workers,
                              development_mode=True, confirmed=True, chunk_size=5, **kwargs)


@pytest.mark.parametrize("first", ["download", "extract"])
def test_reviewed_batch_joins_both_writers_and_retains_claims(dual, journal, store, first):
    dl, ex, dc, xc = prepare(dual, journal, store, first=first)
    workers = (dl, ex) if first == "download" else (ex, dl)
    result = execute(dual, journal, workers)
    assert len(result.attempts) == 2
    assert all(a.error is None and a.result.outcome == "completed" for a in result.attempts), result
    assert [a.kind for a in result.attempts] == [r.job.kind for r in result.reviewed.proposed]
    events = [e for e in journal.history() if e.action in ("start", "stop")]
    assert [e.action for e in events] == ["start", "start", "stop", "stop"]
    assert events[0].record.kind == first
    assert dl.partial_path.read_bytes() == DOWNLOAD_BYTES
    extraction = next(a.result for a in result.attempts if a.kind == "extract")
    assert (extraction.folder / "first.bin").read_bytes() == b"abc"
    assert extraction.receipt_path.is_file()
    assert all(j.state == "stopped" and j.outcome == "completed" for j in journal.jobs)
    assert set(store.outstanding) == {dc, xc}
    # Joined threads relinquish both lifetime leases without releasing storage.
    with dual.hold_engine("download"), dual.hold_engine("extract"):
        pass


def test_shared_role_dispatches_only_reviewed_older_candidate(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store, shared=True)
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="ordered"):
        execute(dual, journal, (dl, ex))
    assert (journal.history(), store.history()) == before
    result = execute(dual, journal, (dl,))
    assert result.attempts[0].result.outcome == "completed"
    assert [j.state for j in journal.jobs] == ["stopped", "reserved"]
    assert store.outstanding == (dc, xc)


@pytest.mark.parametrize("mode", ["stale", "order", "unconfirmed", "budget"])
def test_batch_refusal_before_any_start(dual, journal, store, mode):
    dl, ex, dc, xc = prepare(dual, journal, store, budget=1 if mode == "budget" else 10)
    reviewed = plan(journal)
    if mode == "stale":
        queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with pytest.raises(PermissionError if mode == "unconfirmed" else ValueError):
        run_reviewed_batch(dual, reviewed, (ex, dl) if mode == "order" else (dl, ex),
                           development_mode=True, confirmed=mode != "unconfirmed")
    assert (journal.history(), store.history()) == before
    assert not dl.partial_path.exists()


def test_first_refusal_does_not_start_second(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store)
    dl.partial_path.write_bytes(b"existing")
    before = journal.history(), store.history()
    result = execute(dual, journal, (dl, ex))
    assert all(a.result is None and a.error for a in result.attempts)
    assert "did not establish" in result.attempts[1].error
    assert (journal.history(), store.history()) == before
    assert dl.partial_path.read_bytes() == b"existing"


def test_second_refusal_releases_start_barrier_not_claims(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)

    def refuse(self, lease):
        raise ValueError("Fixture second admission refusal")

    monkeypatch.setattr(SyntheticExtraction, "preview_dual", refuse)
    result = execute(dual, journal, (dl, ex))
    assert result.attempts[0].result.outcome == "completed"
    assert "Fixture second admission refusal" in result.attempts[1].error
    assert [j.state for j in journal.jobs] == ["stopped", "reserved"]
    assert store.outstanding == (dc, xc)


def test_unreviewed_append_after_first_start_blocks_second(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)
    original = journal.confirm

    def append_after_start(preview, **kwargs):
        result = original(preview, **kwargs)
        if preview.event.action == "start" and preview.event.record.kind == "download":
            queue(journal, request("unreviewed", B), "extract")
        return result

    monkeypatch.setattr(journal, "confirm", append_after_start)
    result = execute(dual, journal, (dl, ex))
    assert result.attempts[0].result.outcome == "completed"
    assert "Unreviewed history" in result.attempts[1].error
    assert [j.state for j in journal.jobs] == ["stopped", "reserved", "queued"]
    assert store.outstanding == (dc, xc)


def test_failed_stop_does_not_interrupt_or_release_other_worker(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)
    original = journal.confirm

    def fail_stop(preview, **kwargs):
        if preview.event.action == "stop" and preview.event.record.kind == "download":
            raise RuntimeError("Fixture download stop failed")
        return original(preview, **kwargs)

    monkeypatch.setattr(journal, "confirm", fail_stop)
    result = execute(dual, journal, (dl, ex))
    assert result.attempts[0].result is None
    assert "Fixture download stop failed" in result.attempts[0].error
    assert result.attempts[1].result.outcome == "completed"
    assert [j.state for j in journal.jobs] == ["started", "stopped"]
    assert dl.partial_path.read_bytes() == DOWNLOAD_BYTES
    assert store.outstanding == (dc, xc)
