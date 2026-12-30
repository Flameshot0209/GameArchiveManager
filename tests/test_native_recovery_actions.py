"""Cross-process recovery of temporary, browser-generated fixtures only."""
from contextlib import contextmanager, nullcontext, closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from unittest.mock import patch

import pytest

from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.generated_capacity import generated_storage, _GeneratedCapacity
from game_archive_manager.library.native_restart_recovery import (
    NativeRecoveryTicket, _open_ticket, acknowledge_native_restart_release,
    confirm_native_recovery_step, inspect_native_restart,
)
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations

DEV = dict(development_mode=True)
CONFIRM = dict(**DEV, confirmed=True, writes_stopped=True)
_SEEDS = ("native_bind_uncertain", "native_async_uncertain_stop", "native_async_uncertain_start",
          "native_settlement_failed", "native_capacity_deferred", "native_fifo", "native_cancel_extraction")


def _seed(case, directory):
    """Use the main-window test driver, retaining its temporary scope for this parent."""
    import test_generated_acquisition_workspace as main
    root = Path(directory).resolve(strict=True)
    if (case not in _SEEDS or root.parent != Path(gettempdir()).resolve(strict=True)
            or not root.name.startswith("gam-reviewed-restart-") or any(root.iterdir())):
        raise ValueError("Empty parent-created recovery test scope required.")
    with patch.object(main, "TemporaryDirectory", return_value=nullcontext(str(root))):
        main._run(case)


class Fixture:
    def __init__(self, root):
        saved, = root.glob("*.saved-locator.json")
        value = json.loads(saved.read_text(encoding="utf-8"))
        self.ticket = NativeRecoveryTicket(Path(value["ticket"]), value["sha256"])
        assert self.ticket.path.is_relative_to(root)
        self.manifest = json.loads(self.ticket.path.read_bytes())
        self.jobs, self.ledger, decision, gate = (
            Path(self.manifest[k]["path"]) for k in ("journal", "reservation", "decision", "gate"))
        self.source = Path(self.manifest["directory"]) / "generated-fixture.zip"
        self.protected = [saved, self.ticket.path, self.source, decision, gate]
        assert all(p.is_relative_to(root) for p in [*self.protected, self.jobs, self.ledger])
        self.original = self.protected_snapshot()

    def protected_snapshot(self):
        return [(p.stat().st_ino, p.read_bytes()) for p in self.protected]

    def stores(self):
        return self.jobs.read_bytes(), self.ledger.read_bytes()

    def inspect(self):
        return inspect_native_restart(self.ticket, **DEV)

    def run(self, review, **kwargs):
        step = review.next_step
        return confirm_native_recovery_step(self.ticket, step.action, step.review_sha256,
            **{**CONFIRM, "capacity_authorized": step.action in ("reserve", "retry"), **kwargs})

    def command(self, review):
        return [sys.executable, "-B", "-m", "game_archive_manager.library.native_restart_recovery",
                "--development-mode", "--ticket", str(self.ticket.path), "--sha256", self.ticket.sha256,
                "--confirm-recovery", review.next_step.action, "--review-sha256",
                review.next_step.review_sha256, "--writes-stopped"]


@contextmanager
def retained(case):
    with TemporaryDirectory(prefix="gam-reviewed-restart-") as tmp:
        root = Path(tmp).resolve(strict=True)
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), case, str(root)],
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu"),
            capture_output=True, text=True, timeout=85)
        assert result.returncode == 0 and "PASS " + case in result.stdout, result.stdout + result.stderr
        fixture = Fixture(root)
        yield fixture
        assert fixture.protected_snapshot() == fixture.original


@contextmanager
def lost_response(cls, method):
    original = getattr(cls, method)

    def after_commit(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("Lost the fixture commit response")

    with patch.object(cls, method, after_commit), pytest.raises(OSError, match="Lost the fixture"):
        yield


def _history(path, table):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return db.execute(f"SELECT * FROM {table} ORDER BY revision").fetchall()


def test_unbound_source_attestation_gate_identity_and_cancel():
    with retained("native_bind_uncertain") as f:
        review, before = f.inspect(), f.stores()
        assert review.next_step.action == "bind"
        for flag in ("confirmed", "development_mode", "writes_stopped"):
            with pytest.raises(PermissionError):
                f.run(review, **{flag: False})
        with pytest.raises(PermissionError):
            f.run(review, capacity_authorized=True)
        with pytest.raises(ValueError):
            confirm_native_recovery_step(f.ticket, "extract", review.next_step.review_sha256, **CONFIRM)
        with pytest.raises(ValueError):
            confirm_native_recovery_step(f.ticket, "bind", "0"*64, **CONFIRM)
        with _open_ticket(f.ticket), pytest.raises(WorkerBusyError):
            f.run(review)
        old = f.ticket.path.with_suffix(".original")
        f.ticket.path.rename(old)
        f.ticket.path.write_bytes(old.read_bytes())
        with pytest.raises(ValueError, match="Stale"):
            f.run(review)
        old.replace(f.ticket.path)
        raw = f.source.read_bytes()
        f.source.write_bytes(b"modified generated archive")
        with pytest.raises(ValueError):
            f.run(review)
        f.source.write_bytes(raw)
        assert f.stores() == before and f.inspect() == review

        with lost_response(PersistentJobJournal, "confirm"):
            f.run(review)
        bound = f.inspect()
        assert bound.job.reservation_id == review.next_step.reservation_id
        assert bound.next_step.action == "extract" and f.stores()[1] == before[1]
        with pytest.raises(ValueError):
            f.run(review)
        # Cancel through the exact child pipe used by the recovery panel.
        child = subprocess.run([*f.command(bound), "--interactive-extraction"], input=b"C",
                               capture_output=True, timeout=30)
        assert child.returncode == 0 and b"GAM-PROGRESS " in child.stderr, child.stderr
        assert json.loads(child.stdout)["job"]["outcome"] == "cancelled"
        cancelled = f.inspect()
        assert cancelled.next_step.action == "settle" and cancelled.inspection.status == "review_required"
        assert not cancelled.inspection.folder.exists()
        finished = f.run(cancelled)
        assert finished.job.outcome == "cancelled" and finished.next_step is None
        assert finished.job.state == "finished" and finished.reservation_revision == 2


def test_restart_after_each_independent_commit_and_ack_gap():
    with retained("native_async_uncertain_start") as f:
        initial = f.inspect()
        assert initial.next_step.action == "interrupt"
        with lost_response(PersistentJobJournal, "confirm"):
            f.run(initial)
        stopped = f.inspect()
        assert stopped.next_step.action == "settle" and stopped.job.outcome == "interrupted"
        assert stopped.reservation_revision == 1 and stopped.job_revision == 4
        with lost_response(PersistentStorageReservations, "confirm_release"):
            f.run(stopped)
        gap = f.inspect()
        assert gap.next_step.action == "ack_incomplete" and gap.acknowledgement_review_sha256 is None
        assert gap.reservation_revision == 2 and gap.job_revision == 4
        with pytest.raises(ValueError):
            acknowledge_native_restart_release(f.ticket, gap.next_step.review_sha256, **CONFIRM)
        with lost_response(PersistentJobJournal, "confirm"):
            f.run(gap)
        retry = f.inspect()
        assert retry.next_step.action == "retry" and retry.job.outcome == "interrupted"
        assert retry.job_revision == 5 and retry.reservation_revision == 2
        with pytest.raises(PermissionError):
            f.run(retry, capacity_authorized=False)
        with lost_response(PersistentJobJournal, "confirm"):
            f.run(retry)
        queued = f.inspect()
        assert queued.next_step.action == "reserve" and queued.job_revision == 6
        with lost_response(PersistentStorageReservations, "confirm_admission"):
            f.run(queued)
        unbound = f.inspect()
        assert unbound.next_step.action == "bind" and unbound.reservation_revision == 3
        bound = f.run(unbound)
        assert bound.job.reservation_id == unbound.next_step.reservation_id != initial.job.reservation_id
        assert bound.job.demand == initial.job.demand and bound.job_revision == 7
        progress = []
        result = f.run(bound, on_progress=progress.append)
        assert [p.members_completed for p in progress] == [0, 1]
        assert result.job.attempt_id != initial.job.attempt_id
        assert result.next_step.action == "settle" and result.inspection.status == "validated_complete"
        with lost_response(PersistentStorageReservations, "confirm_release"):
            f.run(result)
        gap = f.inspect()
        assert gap.acknowledgement_review_sha256 and gap.next_step is None
        final = acknowledge_native_restart_release(f.ticket, gap.acknowledgement_review_sha256, **CONFIRM)
        assert final.job.state == "finished" and final.job.outcome == "completed"
        assert final.job_revision == 10 and final.reservation_revision == 4
        stable = f.stores()
        for stale in (initial, stopped, retry, queued, unbound, bound, result):
            with pytest.raises(ValueError):
                f.run(stale)
        assert f.stores() == stable and f.inspect() == final
        for path, table, prefix, count in ((f.jobs, "job_history", "pre_job", 10),
                                           (f.ledger, "reservation_history", "pre_reservation", 4)):
            events = _history(path, table)
            backups = sorted((_history(p, table) for p in path.parent.glob(prefix + ".*.sqlite3")), key=len)
            assert len(events) == count and backups == [events[:n] for n in range(count)]


def test_corrupt_output_blocks_release_and_concurrent_settlement_is_exactly_once():
    with retained("native_async_uncertain_stop") as f:
        review, before = f.inspect(), f.stores()
        assert review.next_step.action == "settle" and review.job.outcome == "completed"
        member = review.inspection.folder / "generated.iso"
        original = member.read_bytes()
        member.write_bytes(b"damaged output")
        assert f.inspect().next_step is None
        with pytest.raises(ValueError):
            f.run(review)
        assert f.stores() == before
        member.write_bytes(original)
        assert f.inspect() == review
        # Two separate processes, both with the same reviewed snapshot. Lose
        # both replies, then reopen fresh and prove a single release and ack.
        workers = [subprocess.Popen(f.command(review), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                   for _ in range(2)]
        outcomes = []
        for process in workers:
            _, error = process.communicate(timeout=35)
            outcomes.append((process.returncode, error))
        assert sorted(code for code, _ in outcomes) == [0, 2], outcomes
        final = f.inspect()
        assert final.next_step is None and final.job.outcome == "completed" and final.job.state == "finished"
        assert final.inspection == review.inspection and final.reservation_revision == 2 and final.job_revision == 5
        assert member.read_bytes() == original
        assert [json.loads(r[1])["action"] for r in _history(f.ledger, "reservation_history")] == ["admit", "release"]


def test_failed_attempt_retry_rechecks_storage_and_keeps_original_folder():
    with retained("native_settlement_failed") as f:
        review = f.inspect()
        assert review.next_step.action == "retry" and review.job.outcome == "failed"
        previous = review.inspection.folder
        old_files = {p.name: (p.stat().st_ino, p.read_bytes()) for p in previous.iterdir()}
        assert old_files["generated.iso"][1] == b"generated demonstration bytes"
        before = f.stores()
        view, evidence = generated_storage()
        with patch("game_archive_manager.library.native_recovery_actions.generated_storage",
                   return_value=(view, tuple(replace(e, reading=None, reason="fixture offline") for e in evidence))):
            assert f.inspect().next_step is None
            with pytest.raises(ValueError):
                f.run(review)
        assert f.stores() == before
        bound = f.run(review)
        assert bound.job.demand == review.job.demand
        assert bound.job.reservation_id != review.job.reservation_id
        attempt = f.run(bound)
        assert attempt.inspection.folder != previous and attempt.job.attempt_id != review.job.attempt_id
        assert f.run(attempt).inspection.status == "validated_complete"
        assert {p.name: (p.stat().st_ino, p.read_bytes()) for p in previous.iterdir()} == old_files


def test_prior_release_and_replacement_claim_cannot_be_adopted():
    with retained("native_bind_uncertain") as f:
        review = f.inspect()
        with _open_ticket(f.ticket) as frame:
            reservations = frame.gate._reservations
            old = reservations.preview_release(review.next_step.reservation_id, reason="Test incompatible claim")
            reservations.confirm_release(old, confirmed=True, writes_stopped=True)
            view, samples = generated_storage()
            original = reservations.history()[0].evidence
            plan = reservations.preview_admission(review.job.demand, tuple(e.scope for e in original))
            result = reservations.confirm_admission(plan, view=view, provider=_GeneratedCapacity(samples),
                                                    capacity_authorized=True, confirmed=True)
            assert result.decision.admitted
        before = f.stores()
        assert f.inspect().next_step is None and "Conflicting" in f.inspect().recovery_note
        with pytest.raises(ValueError):
            f.run(review)
        assert f.stores() == before


@pytest.mark.parametrize("case,note", [
    ("native_capacity_deferred", "deferred"),
    ("native_fifo", "cannot skip the queue"),
    ("native_cancel_extraction", "Cancelled"),
])
def test_unavailable_actions_preserve_queued_or_terminal_evidence(case, note):
    with retained(case) as f:
        before = f.stores()
        review = f.inspect()
        assert review.next_step is None and review.acknowledgement_review_sha256 is None
        assert note in review.recovery_note
        with pytest.raises(ValueError):
            confirm_native_recovery_step(f.ticket, "extract", "0"*64, **CONFIRM)
        # Version 1 locators are still readable, but cannot invent a capacity
        # source when none was bound before a deferral.
        if case == "native_capacity_deferred":
            data = f.ticket.path.read_bytes()
            legacy = dict(f.manifest, version=1)
            del legacy["capacity_profile"]
            blob = json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()
            f.ticket.path.write_bytes(blob)
            ticket = replace(f.ticket, sha256=sha256(blob).hexdigest())
            assert inspect_native_restart(ticket, **DEV).next_step is None
            f.ticket.path.write_bytes(data)
        assert f.stores() == before


if __name__ == "__main__":
    _seed(*sys.argv[1:])
