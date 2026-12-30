"""Fixture checkpoint evidence, recovery classification and conservative failure paths."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from uuid import uuid4

import pytest

from game_archive_manager.library import transfer_checkpoints as module
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.transfer_checkpoints import PersistentTransferCheckpoints
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from test_cooperative_worker_gate import gate, ready, open_gate
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store, reopen

PAYLOAD = b"0123456789abcdefghi"


def fixture(gate, payload=PAYLOAD):
    return SyntheticTransfer.create(gate, "one", payload, development_mode=True,
                                    checkpointed=True)


def opened(transfer, gate, payload=PAYLOAD):
    return PersistentTransferCheckpoints.open(transfer.checkpoint_store, gate, payload,
                                              development_mode=True)


def cancelled_transfer(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    result = transfer.run(gate, confirmed=True, chunk_size=5,
                          should_cancel=lambda p: p.bytes_written >= 10)
    assert result.outcome == "cancelled" and store.outstanding == (token,)
    return transfer, token


def test_complete_checkpoint_history_precedes_progress(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    book = opened(transfer, gate)
    assert book.history() == () and book.inspect().status == "no_attempt"
    seen = []
    def observe(progress):
        last = book.history()[-1]
        assert last.bytes_flushed == progress.bytes_written
        assert last.ownership.attempt_id == progress.attempt_id
        assert last.ownership.reservation_id == token.reservation_id
        seen.append(progress.bytes_written)
    result = transfer.run(gate, confirmed=True, chunk_size=5, on_progress=observe)
    assert result.outcome == "completed" and seen == [0, 5, 10, 15, 19]
    history = book.history()
    assert [e.bytes_flushed for e in history] == [0, 0, 5, 10, 15, 19]
    assert history[0].output_identity is None
    assert len({e.output_identity for e in history[1:]}) == 1
    assert all(e.ownership == result.ownership for e in history)
    report = book.inspect()
    assert (report.status, report.observed_bytes, report.total_bytes) == (
        "validated_complete", 19, 19)
    assert report.checkpoint == history[-1]
    assert store.outstanding == (token,) and journal.jobs[0].outcome == "completed"
    backups = tuple(book.store.path.parent.glob("pre_checkpoint.*.sqlite3"))
    assert len(backups) == len(history)
    counts = []
    for backup in backups:
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as db:
            counts.append(db.execute("SELECT COUNT(*) FROM checkpoint_history").fetchone()[0])
    assert sorted(counts) == list(range(len(history)))


def test_cancelled_partial_reopens_with_exact_new_handles(gate, journal, store):
    transfer, token = cancelled_transfer(gate, journal, store)
    before = opened(transfer, gate).history()
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other_gate = open_gate(gate, jobs, ledger)
        book = opened(transfer, other_gate)
        assert book.history() == before
        snapshot = book.inspect()
        assert snapshot.status == "validated_partial" and snapshot.observed_bytes == 10
        assert snapshot.checkpoint.bytes_flushed == 10
        assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
        assert ledger.outstanding == (token,) and jobs.jobs[0].outcome == "cancelled"
        assert book.history() == before


def test_initial_cancellation_records_intent_without_output(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    result = transfer.run(gate, confirmed=True, should_cancel=lambda p: True)
    book = opened(transfer, gate)
    assert result.outcome == "cancelled" and result.partial_path is None
    assert len(book.history()) == 1 and book.history()[0].output_identity is None
    assert book.inspect().status == "no_output"
    assert store.outstanding == (token,)


def test_interrupt_after_checkpoint_retains_validated_prefix_but_no_stop(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    def interrupt(p):
        if p.bytes_written == 5:
            raise KeyboardInterrupt("fixture interruption")
    with pytest.raises(KeyboardInterrupt):
        transfer.run(gate, confirmed=True, chunk_size=5, on_progress=interrupt)
    assert journal.jobs[0].state == "started" and store.outstanding == (token,)
    report = opened(transfer, gate).inspect()
    assert report.status == "validated_partial" and report.observed_bytes == 5
    assert not journal.snapshot().complete


@pytest.mark.parametrize("change,status,observed", [
    ("extra", "extra_output", 11),
    ("short", "short_output", 9),
    ("same_size_wrong_content", "content_mismatch", 10),
    ("missing", "missing_output", None),
    ("replacement", "changed_output", None),
])
def test_partial_inspection_refuses_changed_evidence(gate, journal, store, change, status, observed):
    transfer, token = cancelled_transfer(gate, journal, store)
    path = transfer.partial_path
    if change == "extra":
        with path.open("ab") as f:
            f.write(b"x")
    elif change == "short":
        with path.open("r+b") as f:
            f.truncate(9)
    elif change == "same_size_wrong_content":
        with path.open("r+b") as f:
            f.write(b"x")
    elif change == "missing":
        path.rename(path.with_name("preserved-original"))
    else:
        path.rename(path.with_name("preserved-original"))
        path.write_bytes(PAYLOAD[:10])
    book = opened(transfer, gate)
    before = book.history(), journal.history(), store.history()
    report = book.inspect()
    assert (report.status, report.observed_bytes) == (status, observed)
    assert report.checkpoint.bytes_flushed == 10
    assert (book.history(), journal.history(), store.history()) == before
    assert store.outstanding == (token,)


def test_uncheckpointed_output_is_not_adopted(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    transfer.partial_path.write_bytes(PAYLOAD[:5])
    book = opened(transfer, gate)
    assert book.inspect().status == "uncheckpointed_output"
    with pytest.raises(FileExistsError):
        transfer.run(gate, confirmed=True)
    assert book.history() == () and journal.jobs[0].state == "reserved"
    assert transfer.partial_path.read_bytes() == PAYLOAD[:5] and store.outstanding == (token,)


def test_exact_source_and_store_identity_required(gate, journal, store):
    ready(journal, store)
    transfer = fixture(gate)
    with pytest.raises(PermissionError):
        PersistentTransferCheckpoints.open(transfer.checkpoint_store, gate, PAYLOAD)
    with pytest.raises(ValueError, match="immutable source"):
        opened(transfer, gate, b"x" + PAYLOAD[1:])
    with pytest.raises(ValueError, match="identity"):
        PersistentTransferCheckpoints.open(
            replace(transfer.checkpoint_store, source_id=str(uuid4())),
            gate, PAYLOAD, development_mode=True)
    assert opened(transfer, gate).history() == ()


def test_checkpoint_chunk_limit_and_legacy_mode(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate, b"x" * (module.MAX_CHECKPOINT_CHUNKS + 1))
    with pytest.raises(ValueError, match="chunk count"):
        transfer.run(gate, confirmed=True, chunk_size=1)
    assert opened(transfer, gate, b"x" * (module.MAX_CHECKPOINT_CHUNKS + 1)).history() == ()
    legacy = SyntheticTransfer.create(gate, "one", PAYLOAD, development_mode=True)
    assert legacy.checkpoint_store is None
    assert journal.jobs[0].state == "reserved" and store.outstanding == (token,)


def test_gate_excludes_checkpoint_inspection_during_transfer(gate, journal, store):
    ready(journal, store)
    transfer = fixture(gate)
    book = opened(transfer, gate)
    def observe(progress):
        with pytest.raises(WorkerBusyError):
            book.inspect()
    assert transfer.run(gate, confirmed=True, chunk_size=5,
                        on_progress=observe).outcome == "completed"


def test_checkpoint_begin_failure_retains_unresolved_intent(gate, journal, store, monkeypatch):
    token = ready(journal, store)
    transfer = fixture(gate)
    def fail(*args, **kwargs):
        raise OSError("fixture checkpoint begin failure")
    monkeypatch.setattr(PersistentTransferCheckpoints, "begin", fail)
    with pytest.raises(OSError, match="begin failure"):
        transfer.run(gate, confirmed=True)
    assert opened(transfer, gate).history() == ()
    assert not transfer.partial_path.exists()
    assert journal.jobs[0].state == "started" and store.outstanding == (token,)


@pytest.mark.parametrize("stage", ["flush", "backup", "post_insert"])
def test_failed_checkpoint_never_advances_durable_count(gate, journal, store, monkeypatch, stage):
    token = ready(journal, store)
    transfer = fixture(gate)
    if stage == "flush":
        original = module.os.fsync
        calls = 0
        def fail(fd):
            nonlocal calls
            calls += 1
            if calls == 3:  # output identity, first chunk, second chunk
                raise OSError("fixture checkpoint flush failure")
            return original(fd)
        monkeypatch.setattr(module.os, "fsync", fail)
    elif stage == "backup":
        original = PersistentTransferCheckpoints._backup
        def fail(self, history):
            if len(history) == 3:
                raise OSError("fixture checkpoint backup failure")
            return original(self, history)
        monkeypatch.setattr(PersistentTransferCheckpoints, "_backup", fail)
    else:
        original = PersistentTransferCheckpoints._read
        def fail(self, db):
            history = original(self, db)
            if len(history) == 4:
                raise OSError("fixture checkpoint post-insert failure")
            return history
        monkeypatch.setattr(PersistentTransferCheckpoints, "_read", fail)
    result = transfer.run(gate, confirmed=True, chunk_size=5)
    book = opened(transfer, gate)
    assert result.outcome == "failed" and "checkpoint" in result.error
    assert result.bytes_written == 10
    assert [e.bytes_flushed for e in book.history()] == [0, 0, 5]
    assert book.inspect().status == "extra_output" and book.inspect().observed_bytes == 10
    assert journal.jobs[0].outcome == "failed" and store.outstanding == (token,)


@pytest.mark.parametrize("tamper", ["schema", "noncanonical", "wrong_attempt", "decreasing_count", "missing_revision"])
def test_reopen_refuses_corrupt_checkpoint_history(gate, journal, store, tamper):
    transfer, _ = cancelled_transfer(gate, journal, store)
    import json
    with closing(sqlite3.connect(transfer.checkpoint_store.path)) as db, db:
        if tamper == "schema":
            db.execute("CREATE TABLE unexpected(x)")
        elif tamper == "missing_revision":
            db.execute("DELETE FROM checkpoint_history WHERE revision=2")
        else:
            raw, = db.execute("SELECT payload_json FROM checkpoint_history WHERE revision=4").fetchone()
            if tamper == "noncanonical":
                raw += " "
            else:
                item = json.loads(raw)
                if tamper == "wrong_attempt":
                    item["ownership"]["attempt_id"] = str(uuid4())
                else:
                    item["bytes_flushed"] = 4
                raw = json.dumps(item, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            db.execute("UPDATE checkpoint_history SET payload_json=? WHERE revision=4", (raw,))
    with pytest.raises(ValueError):
        opened(transfer, gate)


def test_checkpoint_store_replacement_refused(gate, journal, store):
    transfer, _ = cancelled_transfer(gate, journal, store)
    path = transfer.checkpoint_store.path
    path.rename(path.with_name("preserved-checkpoints.sqlite3"))
    path.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="identity"):
        opened(transfer, gate)


def test_inspection_never_releases_even_when_complete(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    transfer.run(gate, confirmed=True)
    book = opened(transfer, gate)
    before = store.history(), journal.history(), book.history()
    assert book.inspect().status == "validated_complete"
    assert (store.history(), journal.history(), book.history()) == before
    assert store.outstanding == (token,)


def test_reopen_attempt_without_in_memory_descriptor(gate, journal, store):
    transfer, token = cancelled_transfer(gate, journal, store)
    folder = transfer.partial_path.parent
    attempt_id = journal.jobs[0].attempt_id
    expected_store = transfer.checkpoint_store
    expected_history = opened(transfer, gate).history()
    del transfer
    # No saved TransferCheckpointStore is supplied to the recovery API.
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other_gate = open_gate(gate, jobs, ledger)
        book = PersistentTransferCheckpoints.reopen_attempt(
            other_gate, folder, "one", attempt_id, PAYLOAD, development_mode=True)
        assert book.store == expected_store and book.history() == expected_history
        report = book.inspect()
        assert report.status == "validated_partial" and report.observed_bytes == 10
        assert ledger.outstanding == (token,) and jobs.jobs[0].outcome == "cancelled"


@pytest.mark.parametrize("mismatch", ["source", "job", "attempt"])
def test_reopen_attempt_refuses_wrong_source_or_attempt(gate, journal, store, mismatch):
    transfer, token = cancelled_transfer(gate, journal, store)
    before = opened(transfer, gate).history()
    payload = b"x" + PAYLOAD[1:] if mismatch == "source" else PAYLOAD
    job = "other" if mismatch == "job" else "one"
    attempt = str(uuid4()) if mismatch == "attempt" else journal.jobs[0].attempt_id
    with pytest.raises(ValueError):
        PersistentTransferCheckpoints.reopen_attempt(
            gate, transfer.partial_path.parent, job, attempt, payload,
            development_mode=True)
    assert opened(transfer, gate).history() == before
    assert store.outstanding == (token,)


def test_reopen_attempt_refuses_unbound_fixture(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    with pytest.raises(ValueError, match="historical checkpoint attempt"):
        PersistentTransferCheckpoints.reopen_attempt(
            gate, transfer.partial_path.parent, "one", str(uuid4()), PAYLOAD,
            development_mode=True)
    assert opened(transfer, gate).history() == ()
    assert journal.jobs[0].state == "reserved" and store.outstanding == (token,)


def test_reopen_attempt_refuses_copied_sidecar(gate, journal, store):
    from shutil import copyfile
    transfer, token = cancelled_transfer(gate, journal, store)
    path = transfer.checkpoint_store.path
    preserved = path.with_name("preserved-checkpoints.sqlite3")
    path.rename(preserved)
    copyfile(preserved, path)
    before = path.read_bytes(), preserved.read_bytes()
    with pytest.raises(ValueError, match="identity"):
        PersistentTransferCheckpoints.reopen_attempt(
            gate, path.parent, "one", journal.jobs[0].attempt_id, PAYLOAD,
            development_mode=True)
    assert (path.read_bytes(), preserved.read_bytes()) == before
    assert store.outstanding == (token,)


def test_reopen_attempt_refuses_other_directory_and_requires_opt_in(gate, journal, store, tmp_path):
    transfer, token = cancelled_transfer(gate, journal, store)
    attempt = journal.jobs[0].attempt_id
    with pytest.raises(PermissionError):
        PersistentTransferCheckpoints.reopen_attempt(
            gate, transfer.partial_path.parent, "one", attempt, PAYLOAD)
    with pytest.raises(ValueError, match="fixture directory"):
        PersistentTransferCheckpoints.reopen_attempt(
            gate, tmp_path.resolve(), "one", attempt, PAYLOAD, development_mode=True)
    assert store.outstanding == (token,)


def test_reopen_attempt_requires_cooperative_exclusion(gate, journal, store):
    transfer, token = cancelled_transfer(gate, journal, store)
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            PersistentTransferCheckpoints.reopen_attempt(
                gate, transfer.partial_path.parent, "one", journal.jobs[0].attempt_id,
                PAYLOAD, development_mode=True)
    assert store.outstanding == (token,)
