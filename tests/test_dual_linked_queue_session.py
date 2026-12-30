"""Successive explicit synthetic linked sessions, no real data or implicit settlement."""
from dataclasses import replace

import pytest

from game_archive_manager.library.dual_linked_queue_session import ReviewedLinkedQueueSession
from game_archive_manager.library.dual_linked_download_run import ReviewedLinkedDownloadRun
from game_archive_manager.library.dual_linked_queue_handoff import ReviewedLinkedQueueHandoff
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from test_dual_engine_lifetime_gate import dual
from test_dual_engine_planner import reserve, request
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, admit
from test_storage_reservation import A, B, SA, SB, Provider
from test_synthetic_extraction import PAYLOAD


def catalog(dual, journal, store, count=2, payload=PAYLOAD):
    pairs = []
    for number in range(count):
        download, extract = f"download-{number}", f"extract-{number}"
        demand = StorageDemand(download, ByteBudget(A, len(payload)),
                               ByteBudget(A, len(payload)), ByteBudget(A, 0))
        queue(journal, demand, "download")
        claim = admit(store, demand, scopes=(SA,), provider=Provider(10000, 10000)).decision.reservation
        assert claim is not None
        transition(journal, "bind", job=download, reservation_id=claim.reservation_id)
        reserve(journal, store, StorageDemand(extract, ByteBudget(A, 0),
                    ByteBudget(B, 10), ByteBudget(B, 10)), "extract", (SB,))
        pairs.append((SyntheticTransfer.create_dual(dual, download, payload,
                        development_mode=True), extract))
    return tuple(pairs)


def session(dual, pairs):
    return ReviewedLinkedQueueSession(dual, pairs, chunk_size=64, development_mode=True)


def dispatch(s, stage):
    review = s.review_next()
    assert review.stage == stage
    return s.confirm_next(review, confirmed=True)


def settle(s, stage):
    review = s.review_next()
    assert review.stage == stage
    return s.confirm_settlement(review, reason="Independent fixture write-stop review",
                                writes_stopped=True, confirmed=True)


def test_two_pairs_complete_only_after_each_exact_review_and_settlement(dual, journal, store):
    pairs = catalog(dual, journal, store)
    s = session(dual, pairs)
    for index, (worker, extract) in enumerate(pairs):
        before = journal.history(), store.history()
        p = s.review_next()
        assert (p.stage, p.pair_number, p.download_job_id, p.extraction_job_id) == (
            "download_ready", index + 1, worker._job_id, extract)
        assert (journal.history(), store.history()) == before
        run = s.confirm_next(p, confirmed=True)
        assert run.stage == "publication_required", run.error
        assert len(store.outstanding) == 4 - 2 * index
        assert len(journal.history()) == len(before[0]) + 2
        assert store.history() == before[1]
        publication = dispatch(s, "publication_required")
        assert publication.status == "validated_final"
        assert len(store.outstanding) == 4 - 2 * index
        assert len(journal.history()) == len(before[0]) + 2
        result = settle(s, "download_settlement_required")
        assert result.items[0].kind == "download"
        assert len(store.outstanding) == 3 - 2 * index
        result = dispatch(s, "extraction_ready")
        assert result.outcome == "completed", result.error
        assert (result.folder / "first.bin").read_bytes() == b"abc"
        assert len(store.outstanding) == 3 - 2 * index
        assert s.completed_pairs == index
        result = settle(s, "extraction_settlement_required")
        assert result.items[0].kind == "extract"
        assert s.completed_pairs == index + 1
        assert len(store.outstanding) == 2 - 2 * index
        assert len(journal.history()) == len(before[0]) + 6
        assert len(store.history()) == len(before[1]) + 2
    assert s.review_next().stage == "complete"
    assert all(job.state == "finished" for job in journal.jobs)


@pytest.mark.parametrize("mode", ["reversed", "unregistered"])
def test_out_of_order_refusal_does_not_admit_or_release(dual, journal, store, mode):
    if mode == "unregistered":
        reserve(journal, store, request("older"), "download", (SA,))
    pairs = catalog(dual, journal, store)
    s = session(dual, pairs[::-1] if mode == "reversed" else pairs)
    before = journal.history(), store.history()
    p = s.review_next()
    assert p.stage == "out_of_order"
    with pytest.raises(ValueError):
        s.confirm_next(p, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert all(not worker.partial_path.exists() for worker, _ in pairs)


@pytest.mark.parametrize("mode", ["forged", "superseded", "unconfirmed", "wrong_operation"])
def test_download_requires_exact_current_action_review(dual, journal, store, mode):
    pairs = catalog(dual, journal, store, 1)
    s = session(dual, pairs)
    p = s.review_next()
    before = journal.history(), store.history()
    if mode == "superseded":
        s.review_next()
    error = PermissionError if mode == "unconfirmed" else ValueError
    with pytest.raises(error):
        if mode == "wrong_operation":
            s.confirm_settlement(p, reason="Fixture attestation", writes_stopped=True, confirmed=True)
        else:
            s.confirm_next(replace(p) if mode == "forged" else p, confirmed=mode != "unconfirmed")
    assert (journal.history(), store.history()) == before
    assert not pairs[0][0].partial_path.exists()


def test_pause_resume_requires_fresh_review_and_preserves_claims(dual, journal, store):
    pairs = catalog(dual, journal, store, 1)
    s = session(dual, pairs)
    p = s.review_next()
    s.request_pause()
    before = journal.history(), store.history()
    with pytest.raises(RuntimeError):
        s.confirm_next(p, confirmed=True)
    assert s.review_next().stage == "paused"
    with pytest.raises(PermissionError):
        s.resume()
    s.resume(confirmed=True)
    with pytest.raises(ValueError):
        s.confirm_next(p, confirmed=True)
    assert (journal.history(), store.history()) == before
    dispatch(s, "download_ready")
    s.request_pause()
    assert s.review_next().stage == "paused"
    assert len(store.outstanding) == 2
    s.resume(confirmed=True)
    dispatch(s, "publication_required")
    s.request_pause()
    settle(s, "download_settlement_required")
    assert s.review_next().stage == "paused"
    assert len(store.outstanding) == 1
    s.resume(confirmed=True)
    dispatch(s, "extraction_ready")
    settle(s, "extraction_settlement_required")
    assert s.review_next().stage == "complete"


def test_external_queue_append_halts_session(dual, journal, store):
    pairs = catalog(dual, journal, store, 1)
    s = session(dual, pairs)
    p = s.review_next()
    queue(journal, request("unrelated"), "download")
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="history changed"):
        s.confirm_next(p, confirmed=True)
    assert s.stage == "review_required"
    assert (journal.history(), store.history()) == before
    with pytest.raises(RuntimeError):
        s.review_next()


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_settlement_attestation_separate_and_ack_failure_halts(dual, journal, store, monkeypatch, kind):
    s = session(dual, catalog(dual, journal, store, 1))
    dispatch(s, "download_ready")
    dispatch(s, "publication_required")
    if kind == "extract":
        settle(s, "download_settlement_required")
        dispatch(s, "extraction_ready")
    p = s.review_next()
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        s.confirm_next(p, confirmed=True)
    with pytest.raises(PermissionError):
        s.confirm_settlement(p, reason="Fixture", writes_stopped=False, confirmed=True)
    assert (journal.history(), store.history()) == before
    original = journal.confirm

    def fail_ack(preview, **kwargs):
        if preview.event.action == "ack_release":
            raise RuntimeError("Fixture acknowledgement failed")
        return original(preview, **kwargs)

    monkeypatch.setattr(journal, "confirm", fail_ack)
    with pytest.raises(RuntimeError, match="acknowledgement failed"):
        s.confirm_settlement(p, reason="Fixture", writes_stopped=True, confirmed=True)
    assert s.stage == "review_required" and s.completed_pairs == 0
    assert journal.history() == before[0]
    assert len(store.history()) == len(before[1]) + 1
    assert sum(j.state == "stopped" for j in journal.jobs) == 1
    with pytest.raises(RuntimeError):
        s.review_next()


@pytest.mark.parametrize("mode", ["opt_in", "empty", "duplicate", "wrong_kind", "too_many"])
def test_catalog_refusal(dual, journal, store, mode):
    pairs = catalog(dual, journal, store, 1)
    if mode == "empty":
        pairs = ()
    elif mode == "duplicate":
        pairs = pairs * 2
    elif mode == "wrong_kind":
        pairs = ((pairs[0][0], pairs[0][0]._job_id),)
    elif mode == "too_many":
        pairs = pairs * 9
    before = journal.history(), store.history()
    with pytest.raises(PermissionError if mode == "opt_in" else ValueError):
        ReviewedLinkedQueueSession(dual, pairs, development_mode=mode != "opt_in")
    assert (journal.history(), store.history()) == before


def test_unrelated_append_after_download_does_not_authorize_publication(dual, journal, store, monkeypatch):
    pairs = catalog(dual, journal, store, 1)
    s = session(dual, pairs)
    original = ReviewedLinkedDownloadRun.confirm

    def confirm_then_append(self, review, **kwargs):
        result = original(self, review, **kwargs)
        assert result.stage == "publication_required"
        queue(journal, request("unrelated"), "download")
        return result

    monkeypatch.setattr(ReviewedLinkedDownloadRun, "confirm", confirm_then_append)
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="Unexpected linked run history"):
        dispatch(s, "download_ready")
    assert s.stage == "review_required"
    assert s.last_result.stage == "publication_required"
    assert pairs[0][0].partial_path.read_bytes() == PAYLOAD
    assert len(journal.history()) == len(before[0]) + 3
    assert store.history() == before[1] and len(store.outstanding) == 2
    with pytest.raises(RuntimeError):
        s.review_next()


def test_unrelated_append_after_extraction_does_not_authorize_settlement(dual, journal, store, monkeypatch):
    s = session(dual, catalog(dual, journal, store, 1))
    dispatch(s, "download_ready")
    dispatch(s, "publication_required")
    settle(s, "download_settlement_required")
    original = ReviewedLinkedQueueHandoff.confirm_next

    def confirm_then_append(self, review, **kwargs):
        result = original(self, review, **kwargs)
        assert result.outcome == "completed"
        queue(journal, request("unrelated"), "download")
        return result

    monkeypatch.setattr(ReviewedLinkedQueueHandoff, "confirm_next", confirm_then_append)
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="Unexpected extraction history"):
        dispatch(s, "extraction_ready")
    assert s.stage == "review_required" and s.completed_pairs == 0
    assert (s.last_result.folder / "first.bin").read_bytes() == b"abc"
    assert len(journal.history()) == len(before[0]) + 3
    assert store.history() == before[1] and len(store.outstanding) == 1


def test_changed_publication_prevents_session_settlement_review(dual, journal, store):
    s = session(dual, catalog(dual, journal, store, 1))
    dispatch(s, "download_ready")
    dispatch(s, "publication_required")
    target = s._finalizer.target_path
    target.write_bytes(b"x" * len(PAYLOAD))
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        s.review_next()
    assert s.stage == "review_required"
    assert (journal.history(), store.history()) == before and len(store.outstanding) == 2
    assert target.read_bytes() == b"x" * len(PAYLOAD)


def test_pause_requested_with_completed_download_waits_at_publication_boundary(dual, journal, store, monkeypatch):
    s = session(dual, catalog(dual, journal, store, 1))
    original = ReviewedLinkedDownloadRun.confirm

    def confirm_then_pause(self, review, **kwargs):
        result = original(self, review, **kwargs)
        s.request_pause()
        return result

    monkeypatch.setattr(ReviewedLinkedDownloadRun, "confirm", confirm_then_pause)
    result = dispatch(s, "download_ready")
    assert result.stage == "publication_required"
    before = journal.history(), store.history()
    assert s.review_next().stage == "paused"
    assert not s._finalizer.target_path.exists()
    assert (journal.history(), store.history()) == before and len(store.outstanding) == 2
    s.resume(confirmed=True)
    assert dispatch(s, "publication_required").status == "validated_final"
    assert len(store.outstanding) == 2


@pytest.mark.parametrize("method", ["BZIP2", "LZMA", "ZSTANDARD"])
def test_compressed_zip_verified_linked_lifecycle(dual, journal, store, method):
    import zipfile
    from test_zip_fixture import archive

    payload = archive([("first.bin", b"abc"), ("second.bin", b"defg"),
                       ("empty.txt", b"")], getattr(zipfile, "ZIP_" + method))
    pairs = catalog(dual, journal, store, count=1, payload=payload)
    s = session(dual, pairs)
    before = journal.history(), store.history()
    review = s.review_next()
    assert review.stage == "download_ready"
    assert (journal.history(), store.history()) == before
    run = s.confirm_next(review, confirmed=True)
    assert run.stage == "publication_required", run.error
    publication = dispatch(s, "publication_required")
    assert publication.status == "validated_final"
    assert len(store.outstanding) == 2
    result = settle(s, "download_settlement_required")
    assert result.items[0].kind == "download"
    assert len(store.outstanding) == 1
    extraction = dispatch(s, "extraction_ready")
    assert extraction.outcome == "completed", extraction.error
    assert extraction.bytes_completed == 7
    assert extraction.members_completed == 3
    assert (extraction.folder / "first.bin").read_bytes() == b"abc"
    assert (extraction.folder / "second.bin").read_bytes() == b"defg"
    assert (extraction.folder / "empty.txt").read_bytes() == b""
    assert s.completed_pairs == 0 and len(store.outstanding) == 1
    settlement = settle(s, "extraction_settlement_required")
    assert settlement.items[0].kind == "extract"
    assert s.completed_pairs == 1
    assert s.review_next().stage == "complete"
    assert not store.outstanding
    assert all(job.state == "finished" for job in journal.jobs)
    assert len(journal.history()) == len(before[0]) + 6
    assert len(store.history()) == len(before[1]) + 2
    s.close()
