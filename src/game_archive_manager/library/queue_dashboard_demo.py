"""Standalone, development-only dashboard over newly generated fixture histories.

The two fixed scenarios contain no real archives, worker runs or actual
capacity measurements. Store handles close before the dashboard is displayed.
No input paths, runtime refresh, dispatch or production settings are accepted.
"""
import argparse
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from .persistent_job_journal import PersistentJobJournal
from .persistent_storage_reservations import PersistentStorageReservations
from .queue_dashboard import QueueDashboardSnapshot, capture_queue_dashboard
from .queue_dashboard_panel import QueueDashboardPanel
from .storage_reservation import ByteBudget, CapacityReading, CapacityScope, StorageDemand

_A = "01234567-89ab-4cde-8012-3456789abcde"
_B = "11234567-89ab-4cde-8012-3456789abcde"
_ROOTS = {_A: "D:\\", _B: "E:\\"}
_SCENARIOS = ("ready", "blocked")


class _FixtureCapacity:
    def root_volume_id(self, root):
        return next(volume for volume, name in _ROOTS.items() if name == root)

    def capacity(self, root):
        self.root_volume_id(root)
        return CapacityReading(65536, 65536)


def _request(job, volume, *, unknown=False):
    return StorageDemand(job, ByteBudget(volume, 0),
                         ByteBudget(volume, None if unknown else 128),
                         ByteBudget(volume, 32))


def _queue(journal, demand, kind):
    journal.confirm(journal.preview_queue(demand, kind,
        reason="Generated dashboard fixture"), confirmed=True)


def _admit(store, demand, volume, view):
    scope = CapacityScope(volume, _ROOTS[volume])
    result = store.confirm_admission(store.preview_admission(demand, (scope,)),
        view=view, provider=_FixtureCapacity(), capacity_authorized=True,
        confirmed=True)
    if result.decision.reservation is None:
        raise RuntimeError("Generated dashboard admission refused.")
    return result.decision.reservation


def _reserve(journal, store, job, kind, volume, view):
    demand = _request(job, volume)
    _queue(journal, demand, kind)
    claim = _admit(store, demand, volume, view)
    journal.confirm(journal.preview_transition(job, "bind",
        reservation_id=claim.reservation_id, reason="Generated fixture claim"),
        confirmed=True)


def _fingerprint(root):
    # Only the newly created fixture directory is examined. Include backups
    # and any other files so opening/closing the dashboard cannot hide a write.
    return tuple((path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
                 for path in sorted(root.rglob("*")) if path.is_file())


@dataclass(frozen=True)
class DashboardDemo:
    root: Path
    snapshot: QueueDashboardSnapshot
    evidence: tuple[tuple[str, str], ...]

    def verify_unchanged(self):
        if _fingerprint(self.root) != self.evidence:
            raise RuntimeError("Generated dashboard fixture evidence changed.")


def create_demo(*, scenario="ready", development_mode=False):
    if development_mode is not True:
        raise PermissionError("Explicit development-only dashboard demo required.")
    if scenario not in _SCENARIOS:
        raise ValueError("Unknown generated dashboard scenario.")
    root = Path(mkdtemp(prefix="gam-dashboard-demo-")).resolve(strict=True)
    store = journal = None
    try:
        store = PersistentStorageReservations.create(root, "synthetic-dashboard-demo",
            safety_floor_bytes=10, development_mode=True)
        journal = PersistentJobJournal.create(store, development_mode=True)
        view = reconcile_volumes((), VolumeSnapshot(tuple(
            VolumeObservation(volume, (name,)) for volume, name in _ROOTS.items()), True))
        _reserve(journal, store, "demo-download-first", "download", _A, view)
        _reserve(journal, store, "demo-download-next", "download", _B, view)
        _reserve(journal, store, "demo-extract-shared", "extract", _A, view)
        _queue(journal, _request("demo-extract-unknown", _B, unknown=True), "extract")
        cancelled = _request("demo-cancelled", _B)
        _queue(journal, cancelled, "extract")
        journal.confirm(journal.preview_transition(cancelled.job_id, "cancel_queued",
            reason="Generated fixture cancellation"), confirmed=True)
        if scenario == "blocked":
            _admit(store, _request("demo-orphan-claim", _B), _B, view)
        before = _fingerprint(root)
        snapshot = capture_queue_dashboard(journal, development_mode=True)
        if _fingerprint(root) != before:
            raise RuntimeError("Dashboard capture changed generated evidence.")
    finally:
        if journal is not None:
            journal.close()
        if store is not None:
            store.close()
    demo = DashboardDemo(root, snapshot, before)
    demo.verify_unchanged()
    return demo


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--scenario", choices=_SCENARIOS, default="ready")
    parser.add_argument("--smoke", action="store_true",
                        help="Offscreen startup, filtering and closure only.")
    args = parser.parse_args(argv)
    if QApplication.instance() is not None:
        raise RuntimeError("Launch the standalone dashboard in its own process.")
    if args.smoke:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication([])
    demo = create_demo(scenario=args.scenario, development_mode=True)
    print(f"Retained generated dashboard fixture: {demo.root}", flush=True)
    panel = QueueDashboardPanel(demo.snapshot, development_mode=True)
    panel.resize(1020, 720)
    panel.show()
    if args.smoke:
        panel.kind_filter.setCurrentText("extract")
        if panel.table.rowCount() != 3:
            raise RuntimeError("Unexpected generated dashboard filter result.")
        panel.status_filter.setCurrentText("terminal")
        if panel.table.rowCount() != 1:
            raise RuntimeError("Unexpected generated dashboard terminal result.")
        QTimer.singleShot(0, panel.close)
    result = app.exec()
    demo.verify_unchanged()
    if args.smoke:
        if result != 0 or panel.isVisible():
            raise RuntimeError("Dashboard smoke did not close normally.")
        print("DASHBOARD_DEMO_SMOKE_PASSED", flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
