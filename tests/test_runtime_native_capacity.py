"""Exercise actual native review/transfer capacity on a scoped generated run."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import pytest

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


@pytest.mark.parametrize("profile", ("conservative", "balanced"))
@pytest.mark.parametrize("gated", (False, True))
def test_scoped_native_capacity(profile, gated):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    with TemporaryDirectory(prefix="gam-native-capacity-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), tmp, profile, str(int(gated))],
                                env=env, capture_output=True, text=True, timeout=100)
        assert result.returncode == 0 and f"PASS {profile}" in result.stdout, result.stdout + result.stderr


def test_unqualified_profile_refuses_before_generated_allocation():
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-native-capacity-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), tmp, "performance"],
                                env=env, capture_output=True, text=True, timeout=40)
        assert result.returncode == 0 and "PASS performance" in result.stdout, result.stdout + result.stderr


def _exercise(root, profile, gated=False):
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError
    from contextlib import ExitStack
    from game_archive_manager.library.fixture_qt_managed_review_demo import NativeManagedReviewDemo, NativeManagedReviewPanel
    from game_archive_manager.library import fixture_managed_review_demo as generated_module
    from game_archive_manager.library.decision_journal import DecisionJournal
    from game_archive_manager.library.pending_download_review import read_pending_snapshot
    from game_archive_manager.library.source_adapter import review_fixture_source
    from game_archive_manager.library.source_selection import SourceRequest, SourcePolicy

    app = QApplication([])
    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig("portable", profile), **DEV, **CONFIRM)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    if profile == "performance":
        before = tuple(run.directory.iterdir())
        with pytest.raises(ValueError, match="Performance profile"):
            NativeManagedReviewDemo(runtime_run=run, **DEV)
        assert tuple(run.directory.iterdir()) == before
        target = root / "not-created"
        result = subprocess.run([sys.executable, "-B", "-m", "game_archive_manager.library.generated_acquisition_workspace",
                                 "--development-mode", "--smoke", "--confirm-runtime-run",
                                 "--runtime-mode", "portable", "--runtime-profile", "performance",
                                 "--runtime-root", str(target)], capture_output=True, text=True, timeout=20)
        assert result.returncode != 0 and "Performance profile" in result.stderr and not target.exists()
        print("PASS performance", flush=True)
        return

    # Use the existing third generated library row so Balanced can reject a
    # genuinely different prepared request (not merely a duplicate key).
    original_create = generated_module.create_demo

    def create_three(**kwargs):
        demo = original_create(**kwargs)
        candidates = tuple(replace(template, candidate_id=f"candidate-extra-{index}", title="Generated Puzzle")
                           for index, template in enumerate(demo.source.candidates[:2]))
        catalog = replace(demo.source, candidates=(*demo.source.candidates, *candidates))
        journal = DecisionJournal.create(runtime_run=run, **DEV)
        pending = read_pending_snapshot(demo.library_path, platform="PS2", **DEV)
        policy = SourcePolicy(catalog.source_id, "PS2", ("English",), ("USA",), (".zip",), ((".iso",),))
        for entry in pending.rows:
            review = review_fixture_source(pending, SourceRequest(entry.version.version_id), policy, catalog, **DEV)
            journal.flag(review, pending, catalog, expected_revision=journal.snapshot(**DEV).revision, **DEV)
        return replace(demo, journal=journal, source=catalog)

    gate = RuntimeWorkloadGate.create(runtime, **DEV, **CONFIRM) if gated else None
    with patch.object(generated_module, "create_demo", create_three):
        driver = NativeManagedReviewDemo(runtime_run=run, resource_gate=gate, **DEV)
    panel = NativeManagedReviewPanel(driver, **DEV)
    panel.show()
    panel.runtime_receipt_saved.setChecked(True)
    titles = ("Generated Adventure", "Generated Racing", "Generated Puzzle")

    def row(index):
        return next(item for item in driver.controller.capture().rows if item.row.search.target.title == titles[index])

    def prepare(index):
        current = row(index)
        if current.callback is not None and current.callback.phase == "prepared":
            driver.discard(current)
        if not row(index).row.flag.session_open:
            driver.open_review(row(index))
        candidate = next(d.candidate.candidate_id for d in row(index).row.search.selection.decisions if d.status == "eligible")
        driver.prepare(row(index), candidate)

    def wait(predicate):
        end = monotonic() + 25
        while monotonic() < end:
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            if predicate():
                return
            QTest.qWait(10)
        raise AssertionError([(s.status, s.can_dispose) for s in driver._sessions.values()])

    def refuse(index, expected):
        assert driver.native_slots_used == expected and not driver.native_slot_available
        panel.refresh()
        panel.select_flag(row(index).row.flag.flag_id)
        assert not panel.start_button.isEnabled() and not panel.visible_button.isEnabled()
        assert f"{expected}/{expected}" in panel.native_capacity.text()
        paths = tuple(sorted(run.directory.iterdir()))
        journal = driver.generated.demo.journal.path
        original = journal.read_bytes()
        with pytest.raises(ValueError, match="profile capacity"):
            driver.start(row(index))
        with pytest.raises(ValueError, match="profile capacity"):
            driver.open_visible_review(row(index))
        assert driver.session_for(row(index)) is None and tuple(sorted(run.directory.iterdir())) == paths
        assert journal.read_bytes() == original

    prepare(0)
    assert driver.native_limit == (1 if profile == "conservative" else 2)
    assert driver.native_slots_used == 0
    if gated:
        before = tuple(sorted(run.directory.iterdir()))
        with ExitStack() as held:
            for _ in range(gate.policy.max_tasks):
                held.enter_context(gate.hold("export", **DEV, **CONFIRM))
            with pytest.raises(WorkloadBusyError):
                driver.start(row(0))
            assert driver.session_for(row(0)) is None and tuple(sorted(run.directory.iterdir())) == before
    driver.start(row(0))
    first = driver.session_for(row(0))
    wait(lambda: first.status.phase == "active")
    prepare(1)
    assert row(1).can_start
    if profile == "conservative":
        refuse(1, 1)
    else:
        visible = driver.open_visible_review(row(1))
        second = driver.session_for(row(1))
        wait(lambda: second.status.phase == "review_ready")
        assert second.status.native_request_id is None
        prepare(2)
        assert row(2).can_start
        refuse(2, 2)
        assert visible.close()
        wait(lambda: driver.native_slots_used == 1 and driver.native_slot_available)
        assert second.status.phase == "deferred"
        # The released visible slot is reusable while the first actual
        # transfer remains active, without weakening its durable evidence.
        prepare(2)
        driver.start(row(2))
        third = driver.session_for(row(2))
        wait(lambda: third.status.phase == "active")
        assert driver.native_slots_used == 2 and not driver.native_slot_available

    driver.pause(row(0))
    wait(lambda: first.status.paused and first.status.pause_pending is None)
    if gated:
        with pytest.raises(WorkloadBusyError):
            with gate.hold("export", **DEV, **CONFIRM):
                pytest.fail("Paused native requests must retain common admission.")
    assert not driver.native_slot_available
    if profile == "conservative":
        refuse(1, 1)
    driver.close_review(row(0))
    assert first.status.phase == "active" and not driver.native_slot_available
    driver.cancel(row(0))
    wait(lambda: first.status.phase == "cancelled" and first.can_dispose)
    assert driver.native_slot_available
    if profile == "conservative":
        # The capacity label updates when native I/O stops. A prepared
        # decision may separately require another exact review after changes.
        wait(lambda: "0/1" in panel.native_capacity.text())
        prepare(1)
        panel.refresh()
        panel.select_flag(row(1).row.flag.flag_id)
        assert panel.start_button.isEnabled() and panel.visible_button.isEnabled()
        visible = driver.open_visible_review(row(1))
        second = driver.session_for(row(1))
        wait(lambda: second.status.phase == "review_ready")
        prepare(2)
        assert row(2).can_start
        refuse(2, 1)
        assert visible.close()
        wait(lambda: driver.native_slot_available and second.can_dispose)
        prepare(2)
        driver.start(row(2))
        third = driver.session_for(row(2))
        wait(lambda: third.status.phase == "active")
    driver.close_review(row(2))
    driver.release(row(2))
    wait(lambda: third.status.phase == "completed" and driver.native_slots_used == 0)
    assert third._output.read_bytes() == driver.generated.payload
    if gated:
        with gate.hold("extraction", **DEV, **CONFIRM):
            if profile == "conservative":
                with pytest.raises(WorkloadBusyError):
                    driver.verify(row(2))
    driver.verify(row(2))
    assert driver.can_close and driver.generated.demo.library_unchanged()
    assert panel.close()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    print(f"PASS {profile}", flush=True)


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2], len(sys.argv) > 3 and sys.argv[3] == "1")
