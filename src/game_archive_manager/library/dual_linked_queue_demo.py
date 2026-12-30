"""Explicit standalone linked queue demonstration; no actual archive paths.

Run only with --development-mode. Creates a new retained temporary directory
and fixed generated ZIP inputs; no external source, production settings or native
archive capacity queries are accepted. The programmatic API may explicitly use a
checked generated runtime root and its immutable trial profile. The standalone
CLI retains the default temporary demo. Nothing dispatches automatically.
"""
import argparse
import os
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import mkdtemp
import zipfile

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from ..core.runtime_root import RuntimeRoot
from .drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from .storage_reservation import ByteBudget, CapacityReading, CapacityScope, StorageDemand
from .persistent_storage_reservations import PersistentStorageReservations
from .persistent_job_journal import PersistentJobJournal
from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .synthetic_transfer import SyntheticTransfer
from .zip_fixture import review_zip_fixture
from .dual_linked_queue_session import ReviewedLinkedQueueSession
from .dual_linked_queue_controller import ReviewedLinkedQueueController
from .dual_linked_queue_panel import SyntheticLinkedQueuePanel

# Logical fixture identifiers only. The provider never opens these roots.
_A = "01234567-89ab-4cde-8012-3456789abcde"
_B = "11234567-89ab-4cde-8012-3456789abcde"
_ROOT_A, _ROOT_B = "D:\\", "E:\\"
_SCOPE_A, _SCOPE_B = CapacityScope(_A, _ROOT_A), CapacityScope(_B, _ROOT_B)
_SCOPE = "synthetic-linked-demo"


class _DemoCapacity:
    def root_volume_id(self, root):
        return {_ROOT_A: _A, _ROOT_B: _B}[root]

    def capacity(self, root):
        self.root_volume_id(root)
        return CapacityReading(65536, 65536)


def _payload(number):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("first.bin", f"Generated pair {number}: first member".encode("ascii"))
        archive.writestr("second.bin", f"Generated pair {number}: second member".encode("ascii"))
        archive.writestr("empty.txt", b"")
    return stream.getvalue()


def _reserve(journal, store, demand, kind, scope, view):
    journal.confirm(journal.preview_queue(demand, kind, reason="Generated demo job"),
                    confirmed=True)
    result = store.confirm_admission(store.preview_admission(demand, (scope,)),
        view=view, provider=_DemoCapacity(), capacity_authorized=True, confirmed=True)
    claim = result.decision.reservation
    if claim is None:
        raise RuntimeError("Unexpected synthetic demo reservation refusal.")
    journal.confirm(journal.preview_transition(demand.job_id, "bind",
        reservation_id=claim.reservation_id, reason="Generated demo reservation"),
        confirmed=True)


@dataclass(frozen=True)
class LinkedQueueDemo:
    root: Path
    store: PersistentStorageReservations
    journal: PersistentJobJournal
    controller: ReviewedLinkedQueueController

    def close(self):
        """Close handles only after the panel has collected controller closure."""
        if not self.controller.status.closed:
            raise RuntimeError("Close the linked controller and collect completion first.")
        self.journal.close()
        self.store.close()


def create_demo(*, development_mode=False, runtime_root=None, runtime_confirmed=False):
    if development_mode is not True:
        raise PermissionError("Explicit development-only demo required.")
    max_live_attempts = 2
    if runtime_root is None:
        if runtime_confirmed is not False:
            raise ValueError("No generated runtime root was selected.")
        root = Path(mkdtemp(prefix="gam-linked-visual-demo-")).resolve(strict=True)
    else:
        if type(runtime_root) is not RuntimeRoot:
            raise ValueError("Exact checked generated runtime root required.")
        config = runtime_root.config
        if config.profile == "performance":
            raise ValueError("Performance profile is not qualified for this generated demo.")
        max_live_attempts = 1 if config.profile == "conservative" else 2
        root = runtime_root.create_fixture_run(confirmed=runtime_confirmed)
    store = journal = None
    try:
        store = PersistentStorageReservations.create(root, _SCOPE,
            safety_floor_bytes=10, development_mode=True)
        journal = PersistentJobJournal.create(store, development_mode=True)
        gate = DualEngineLifetimeGate.create(journal, store, development_mode=True,
                                              max_live_attempts=max_live_attempts)
        view = reconcile_volumes((), VolumeSnapshot((
            VolumeObservation(_A, (_ROOT_A,)), VolumeObservation(_B, (_ROOT_B,))), True))
        pairs = []
        for number in (1, 2):
            download, extract = f"demo-download-{number}", f"demo-extract-{number}"
            payload = _payload(number)
            size = review_zip_fixture(payload, development_mode=True).expanded_bytes
            _reserve(journal, store, StorageDemand(download, ByteBudget(_A, len(payload)),
                ByteBudget(_A, len(payload)), ByteBudget(_A, 0)), "download", _SCOPE_A, view)
            _reserve(journal, store, StorageDemand(extract, ByteBudget(_A, 0),
                ByteBudget(_B, size), ByteBudget(_B, size)), "extract", _SCOPE_B, view)
            pairs.append((SyntheticTransfer.create_dual(gate, download, payload,
                          development_mode=True), extract))
        session = ReviewedLinkedQueueSession(gate, tuple(pairs), chunk_size=64,
                                             development_mode=True)
        return LinkedQueueDemo(root, store, journal,
            ReviewedLinkedQueueController(session, development_mode=True))
    except BaseException:
        # Preserve the new directory and all partial evidence, never clean it up.
        if journal is not None:
            journal.close()
        if store is not None:
            store.close()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True,
                        help="Explicitly authorize a new generated synthetic demo.")
    parser.add_argument("--smoke", action="store_true",
                        help="Offscreen startup and safe idle close; no dispatch.")
    args = parser.parse_args(argv)
    if QApplication.instance() is not None:
        raise RuntimeError("Launch the standalone demo in its own process.")
    if args.smoke:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication([])
    demo = create_demo(development_mode=True)
    print(f"Retained synthetic fixture directory: {demo.root}", flush=True)
    panel = SyntheticLinkedQueuePanel(demo.controller, development_mode=True)
    panel.resize(760, 650)
    panel.show()
    if args.smoke:
        before = demo.journal.history(), demo.store.history()
        QTimer.singleShot(0, panel.close)
    result = app.exec()
    if not demo.controller.status.closed:
        # An externally terminated event loop is not proof of safe closure.
        # Do not close services underneath a live worker or fabricate settlement.
        raise RuntimeError("Demo event loop ended before controller closure; retained evidence requires review.")
    try:
        if args.smoke:
            if (result != 0 or demo.controller.status.completed_pairs != 0
                    or (demo.journal.history(), demo.store.history()) != before
                    or len(demo.store.outstanding) != 4):
                raise RuntimeError("Smoke run changed initial fixture evidence or did not close cleanly.")
            print("LINKED_DEMO_SMOKE_PASSED", flush=True)
    finally:
        demo.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
