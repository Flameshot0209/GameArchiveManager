"""Actual main-window integration exercises only generated evidence in isolated processes."""
import json
from contextlib import nullcontext as retained_root_context
from dataclasses import replace as clone_dataclass
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp, gettempdir
from time import monotonic
from unittest.mock import patch

import pytest


_CASES = ("explicit_mode", "list_navigation", "tile_navigation", "changed_library",
          "mixed_review_snapshot", "native_handoff", "native_extraction", "native_source_changed", "native_capacity_deferred", "native_bind_uncertain", "native_cancel_extraction", "native_fifo", "stale_native_close", "unknown_length_cancel",
          "queue_snapshot_refusal", "candidate_selection_refresh", "two_job_navigation",
          "native_settlement", "native_settlement_changed", "native_settlement_ack_gap",
          "native_settlement_uncertain", "native_settlement_two_jobs",
          "native_settlement_failed", "native_settlement_cancelled_next",
          "native_async_cancel", "native_async_late_cancel", "native_async_start_refused",
          "native_async_uncertain_stop", "native_async_worker_refused", "native_async_start_ack_lost",
          "native_async_uncertain_start", "native_settlement_ack_uncertain",
          "light_theme", "dark_theme")


_RESTART_CASES = {
    "restart_deferred": ("native_capacity_deferred", "queued", "none outstanding", None),
    "restart_unbound": ("native_bind_uncertain", "queued", "unbound outstanding claim", None),
    "restart_started": ("native_async_uncertain_start", "started", "matching outstanding claim", "review_required"),
    "restart_stopped": ("native_async_uncertain_stop", "stopped", "matching outstanding claim", "validated_complete"),
    "restart_cancelled": ("native_cancel_extraction", "finished", "recorded release acknowledged", "review_required"),
    "restart_failed": ("native_settlement_failed", "finished", "recorded release acknowledged", "review_required"),
    "restart_release_gap": ("native_settlement_uncertain", "stopped", "recorded release, acknowledgement pending", "validated_complete"),
    "restart_release_before_stop": ("native_settlement_uncertain", "stopped", "conflicting recorded release", "validated_complete"),
    "restart_finished": ("native_settlement_ack_uncertain", "finished", "recorded release acknowledged", "validated_complete"),
}


_RESTART_UI_CASES = {
    "restart_ui_deferred": "restart_deferred",
    "restart_ui_unbound": "restart_unbound",
    "restart_ui_started": "restart_started",
    "restart_ui_stopped": "restart_stopped",
    "restart_ui_cancelled": "restart_cancelled",
    "restart_ui_failed": "restart_failed",
    "restart_ui_release_gap": "restart_release_gap",
    "restart_ui_release_before_stop": "restart_release_before_stop",
    "restart_ui_finished": "restart_finished",
    "restart_ui_acknowledge": "restart_release_gap",
}


_PRE_ADMISSION_CASES = {
    "preadmission_attestation": "native_extraction",
    "preadmission_missing_ticket": "native_source_changed",
    "preadmission_replaced_ticket": "native_source_changed",
    "preadmission_changed_ticket": "native_source_changed",
}

_ABRUPT_CASES = {
    "abrupt_before_admission": ("native_extraction", "queued", "none outstanding", "no recorded extraction attempt"),
    "abrupt_after_claim": ("native_bind_uncertain", "queued", "unbound outstanding claim", "no recorded extraction attempt"),
    "abrupt_during_extraction": ("native_async_cancel", "started", "matching outstanding claim", "review_required"),
    "abrupt_after_member": ("native_async_late_cancel", "started", "matching outstanding claim", "review_required"),
    "abrupt_after_binding": ("native_extraction", "reserved", "matching outstanding claim", "no recorded extraction attempt"),
    "abrupt_after_stop": ("native_extraction", "stopped", "matching outstanding claim", "validated_complete"),
    "abrupt_after_release": ("native_settlement_uncertain", "stopped", "recorded release, acknowledgement pending", "validated_complete"),
}


@pytest.mark.parametrize("case", (*_CASES, *_RESTART_CASES, *_RESTART_UI_CASES, *_PRE_ADMISSION_CASES))
def test_generated_main_window(case):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), case],
                            env=env, capture_output=True, text=True, timeout=75)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert f"PASS {case}" in result.stdout


@pytest.mark.parametrize("case", tuple(_ABRUPT_CASES))
def test_generated_abrupt_restart(case):
    """Real self-exit only in a parent-created disposable synthetic child."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    with TemporaryDirectory(prefix="gam-native-hard-exit-tests-") as tmp:
        root = Path(tmp).resolve(strict=True)
        command = [sys.executable, "-B", str(Path(__file__).resolve())]
        # A file (not inherited capture pipes) avoids waiting on a browser child
        # after the deliberate abrupt exit. Never terminate any owner's process.
        log = root/"child.log"
        with log.open("w", encoding="utf-8") as stream:
            result = subprocess.run([*command, case, str(root)], env=env,
                                    stdout=stream, stderr=subprocess.STDOUT, timeout=75)
        assert result.returncode == 73, log.read_text(encoding="utf-8", errors="replace")
        assert (root/"exit-boundary.json").is_file()
        observed = subprocess.run([*command, "--inspect-abrupt", case, str(root)], env=env,
                                  capture_output=True, text=True, timeout=45)
        assert observed.returncode == 0, observed.stdout + "\n" + observed.stderr
        assert f"PASS {case}" in observed.stdout


def _inspect_abrupt(case, root):
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library.native_restart_recovery_panel import NativeRestartRecoveryPanel

    root = Path(root).resolve(strict=True)
    if (root.parent != Path(gettempdir()).resolve(strict=True)
            or not root.name.startswith("gam-native-hard-exit-tests-")):
        raise ValueError("Unexpected disposable abrupt-test root.")
    marker = json.loads((root/"exit-boundary.json").read_text(encoding="utf-8"))
    locator_path = root / marker["locator"]
    assert locator_path.parent == root and locator_path.name.endswith(".saved-locator.json")
    locator_text = locator_path.read_text(encoding="utf-8")
    ticket = Path(json.loads(locator_text)["ticket"])
    assert ticket.is_relative_to(root)
    manifest = json.loads(ticket.read_text(encoding="utf-8"))
    paths = [locator_path, ticket, Path(manifest["directory"])/"generated-fixture.zip"]
    paths.extend(Path(manifest[role]["path"]) for role in ("decision", "reservation", "journal", "gate"))
    assert all(p.is_relative_to(root) for p in paths)
    before = [p.read_bytes() for p in paths]

    # A fresh graphical inspector launches yet another exact read-only process
    # after the original child and its worker/gate have abruptly disappeared.
    app = QApplication([])
    panel = NativeRestartRecoveryPanel(development_mode=True)
    panel.show()
    panel.locator.setPlainText(locator_text)
    panel.inspect_button.click()
    assert panel.busy
    deadline = monotonic() + 35
    while panel.busy and monotonic() < deadline:
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()
    assert not panel.busy, panel.status.text()
    report = panel.report.toPlainText()
    _, state, claim, output = _ABRUPT_CASES[case]
    outcome = "completed" if case in ("abrupt_after_release", "abrupt_after_stop") else "none"
    for expected in ("Recorded state: " + state, "Recorded outcome: " + outcome, "Logical claim: " + claim,
                     "Output inspection: " + output, "Job: " + marker["job_id"]):
        assert expected in report, panel.status.text() + "\n" + report
    if marker["attempt_id"] is not None:
        assert "Attempt: " + marker["attempt_id"] in report
    else:
        assert "Attempt:" not in report
    assert [p.read_bytes() for p in paths] == before
    if case == "abrupt_after_release":
        assert panel.stopped_writes.isEnabled() and not panel.acknowledge_button.isEnabled()
        assert not panel.acknowledge()
        panel.stopped_writes.setChecked(True)
        panel.acknowledge_button.click()
        assert panel.busy and not panel.acknowledge_button.isEnabled()
        deadline = monotonic() + 35
        while panel.busy and monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(20, loop.quit)
            loop.exec()
        assert not panel.busy and "Existing release acknowledged" in panel.status.text(), panel.status.text()
        assert "Recorded state: finished" in panel.report.toPlainText()
        assert "Logical claim: recorded release acknowledged" in panel.report.toPlainText()
        assert not panel.acknowledge_button.isEnabled() and not panel.stopped_writes.isChecked()
        assert [p.read_bytes() for p in paths if p != Path(manifest["journal"]["path"])] == [
            raw for p, raw in zip(paths, before) if p != Path(manifest["journal"]["path"])]
        assert Path(manifest["journal"]["path"]).read_bytes() != before[5]
        assert list(Path(manifest["journal"]["path"]).parent.glob("pre_job.*.sqlite3"))
    else:
        assert not panel.stopped_writes.isEnabled() and not panel.acknowledge()
        _recover_from_exit(case, panel, app, ticket, marker, paths, before, manifest)
    assert panel.close()
    print(f"PASS {case}", flush=True)


def _recover_from_exit(case, panel, app, ticket, marker, paths, before, manifest):
    """Complete the exact retained job through the new window, one confirmed step at a time."""
    from PySide6.QtCore import QEventLoop, QTimer
    from game_archive_manager.library.native_restart_recovery import NativeRecoveryTicket, inspect_native_restart

    locator = json.loads(panel.locator.toPlainText())
    address = NativeRecoveryTicket(ticket, locator["sha256"])

    def inspect():
        return inspect_native_restart(address, development_mode=True)

    def collect():
        deadline = monotonic() + 33
        while panel.busy and monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(10, loop.quit)
            loop.exec()
        assert not panel.busy and panel.report.toPlainText(), panel.status.text()

    original = inspect()
    partial = None
    if case == "abrupt_after_member":
        partial = original.inspection.folder
        prior_files = {p.name: (p.stat().st_ino, p.read_bytes()) for p in partial.iterdir()}
        assert prior_files["generated.iso"][1] == b"generated demonstration bytes"
        assert ".extraction.receipt.json" not in prior_files
    steps = {
        "abrupt_before_admission": ("reserve", "extract", "settle"),
        "abrupt_after_claim": ("bind", "extract", "settle"),
        "abrupt_after_binding": ("extract", "settle"),
        "abrupt_during_extraction": ("interrupt", "retry", "extract", "settle"),
        "abrupt_after_member": ("interrupt", "retry", "extract", "settle"),
        "abrupt_after_stop": ("settle",),
    }[case]
    report = original
    for key in steps:
        assert report.next_step and report.next_step.action == key
        assert panel.confirm_step.isVisible() and panel.step_button.isVisible()
        assert not panel.confirm_step.isChecked() and not panel.step_button.isEnabled() and not panel.run_step()
        assert not panel.cancel_extraction()
        panel.confirm_step.setChecked(True)
        assert panel.step_button.isEnabled()
        if key == "bind":
            panel.locator.setPlainText(json.dumps(locator) + " ")
            assert not panel.step_button.isEnabled() and not panel.confirm_step.isChecked()
            assert not panel.run_step()
            panel.inspect_button.click()
            collect()
            assert inspect() == report
            panel.confirm_step.setChecked(True)
        panel.step_button.click()
        assert panel.busy and not panel.step_button.isEnabled()
        assert not panel.run_step() and not panel.inspect() and not panel.close()
        assert panel.cancel_button.isEnabled() == (key == "extract")
        collect()
        after = inspect()
        assert after.job.demand == original.job.demand
        assert after.job.demand.job_id == marker["job_id"]
        assert "Recorded state: " + after.job.state in panel.report.toPlainText()
        if key == "interrupt":
            assert after.job.state == "finished" and after.job.outcome == "interrupted"
            assert after.inspection.status == "review_required" and after.job.attempt_id == marker["attempt_id"]
        elif key == "retry":
            assert after.job.state == "reserved" and after.job.reservation_id != original.job.reservation_id
            assert after.job.attempt_id is None
        elif key == "bind":
            assert after.reservation_revision == report.reservation_revision
            assert after.job.reservation_id == report.next_step.reservation_id
        elif key == "extract":
            assert after.job.state == "stopped" and after.inspection.status == "validated_complete"
            assert after.job.attempt_id != marker["attempt_id"]
            assert after.reservation_revision == report.reservation_revision
        if partial is not None:
            assert {p.name: (p.stat().st_ino, p.read_bytes()) for p in partial.iterdir()} == prior_files
        report = after
    assert report.job.state == "finished" and report.job.outcome == "completed"
    assert report.claim_status == "recorded release acknowledged"
    assert report.next_step is None and report.acknowledgement_review_sha256 is None
    assert report.inspection.status == "validated_complete" and report.inspection.folder != partial
    assert (report.inspection.folder / "generated.iso").read_bytes() == b"generated demonstration bytes"
    assert (report.job_revision, report.reservation_revision) == ((10, 4) if "retry" in steps else (5, 2))
    assert not panel.run_step() and not panel.acknowledge()
    changes = {Path(manifest[key]["path"]) for key in ("journal", "reservation")}
    assert all(p.read_bytes() == raw for p, raw in zip(paths, before) if p not in changes)
    app.processEvents()


def _run(case, abrupt_root=None):
    original_case = case
    abrupt = _ABRUPT_CASES.get(case)
    if abrupt:
        if abrupt_root is None:
            raise ValueError("Abrupt fixture child requires its parent's disposable root.")
        abrupt_root = Path(abrupt_root).resolve(strict=True)
        if (abrupt_root.parent != Path(gettempdir()).resolve(strict=True)
                or not abrupt_root.name.startswith("gam-native-hard-exit-tests-")):
            raise ValueError("Unexpected disposable abrupt-test root.")
        case = abrupt[0]
    elif abrupt_root is not None:
        raise ValueError("Unexpected abrupt-test root.")
    case = _PRE_ADMISSION_CASES.get(case, case)
    ui_restart = case in _RESTART_UI_CASES
    restart_case = _RESTART_UI_CASES.get(case, case)
    restart = _RESTART_CASES.get(restart_case)
    if restart:
        case = restart[0]
    from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QPoint, Qt, QTimer
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from game_archive_manager.app import MainWindow
    from game_archive_manager.library import (connected_view, decision_journal, manual_decision_demo,
                                               fixture_qt_download)
    from game_archive_manager.library.generated_acquisition_workspace import GeneratedAcquisitionWorkspace
    from game_archive_manager.library.grid_view import _PREFERRED_VERSION_ROLE
    from game_archive_manager.library.tile_view import _DISPLAYED
    from game_archive_manager.library.view import LibraryView

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    if case in ("light_theme", "dark_theme"):
        palette = app.palette()
        foreground, background = ("#ffffff", "#222222") if case == "dark_theme" else ("#111111", "#ffffff")
        for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText, QPalette.ColorRole.Text):
            palette.setColor(role, QColor(foreground))
        for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base, QPalette.ColorRole.Button):
            palette.setColor(role, QColor(background))
        app.setPalette(palette)
    dev = dict(development_mode=True)
    confirm = dict(confirmed=True)

    def wait(predicate, timeout=12):
        end = monotonic() + timeout
        while monotonic() < end:
            app.processEvents()
            if predicate():
                return
            # Drive the real Qt dispatcher while releasing the Python GIL.
            # QTest.qWait in a tight loop heavily starves live Python workers
            # on some hosts; preserve the same deadline and predicate.
            loop = QEventLoop()
            QTimer.singleShot(15, loop.quit)
            loop.exec()
        import faulthandler
        faulthandler.dump_traceback()
        raise AssertionError(f"Main-window fixture timed out: {case}")

    def drain():
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()

    with (retained_root_context(abrupt_root) if abrupt else TemporaryDirectory(prefix="gam-main-acquisition-tests-")) as tmp:
        root = Path(tmp).resolve(strict=True)

        def fixture_directory(*, prefix):
            return mkdtemp(prefix=prefix, dir=root)

        if case == "explicit_mode":
            with pytest.raises(PermissionError):
                GeneratedAcquisitionWorkspace()
            with pytest.raises(ValueError):
                MainWindow(generated_acquisition_mode=1)
            # Ordinary main is unchanged and must not create any generated driver.
            with patch.object(connected_view, "default_development_database", return_value=root/"absent.sqlite3"), \
                 patch("game_archive_manager.library.generated_acquisition_workspace.NativeManagedReviewDemo",
                       side_effect=AssertionError("Generated acquisition constructed without opt-in")):
                default = MainWindow()
                from game_archive_manager.library.native_restart_recovery_panel import NativeRestartRecoveryPanel
                assert default.findChild(NativeRestartRecoveryPanel) is None
                with pytest.raises(PermissionError):
                    NativeRestartRecoveryPanel()
                assert default.acquisition_workspace is None and default.findChild(LibraryView) is not None
                assert not (root/"absent.sqlite3").exists()
                default.close()
                default.deleteLater()
                drain()

        with patch.object(connected_view, "default_development_database", side_effect=AssertionError("Production library access")), \
             patch.object(manual_decision_demo, "mkdtemp", fixture_directory), \
             patch.object(decision_journal, "mkdtemp", fixture_directory), \
             patch.object(fixture_qt_download, "mkdtemp", fixture_directory):
            window = MainWindow(generated_acquisition_mode=True)
            workspace = window.acquisition_workspace
            driver, panel, queue, grid = workspace.driver, workspace.review, workspace.queue, workspace.grid
            window.show()
            app.processEvents()

            def save_prepared_locator():
                # Simulate the operator saving the independently copied digest
                # in a separate fixture file before the explicit attestation.
                before = evidence()
                assert not panel.reserve_button.isEnabled()
                assert panel.copy_recovery_button.isEnabled()
                panel.copy_recovery_button.click()
                ticket = panel._admission_ticket
                assert ticket is not None, panel.extraction_feedback.text()
                locator_text = app.clipboard().text()
                assert json.loads(locator_text) == {"ticket": str(ticket.path), "sha256": ticket.sha256}
                assert ticket.path.is_file() and not panel.locator_saved.isChecked()
                assert panel.locator_saved.isEnabled() and not panel.reserve_button.isEnabled()
                saved = root / (ticket.path.stem + ".saved-locator.json")
                if saved.exists():
                    assert saved.read_text(encoding="utf-8") == locator_text
                else:
                    with saved.open("x", encoding="utf-8") as stream:
                        stream.write(locator_text)
                        stream.flush()
                        os.fsync(stream.fileno())
                assert evidence() == before
                panel.locator_saved.setChecked(True)
                assert panel.reserve_button.isEnabled()
                return ticket, saved

            def abrupt_exit(ticket, saved, job_id, attempt_id=None):
                assert abrupt and root == abrupt_root and saved.is_file()
                assert json.loads(saved.read_text(encoding="utf-8")) == {
                    "ticket": str(ticket.path), "sha256": ticket.sha256}
                with (root/"exit-boundary.json").open("x", encoding="utf-8") as stream:
                    json.dump({"locator": saved.name, "job_id": job_id, "attempt_id": attempt_id}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Only this isolated, parent-created synthetic subprocess;
                # deliberately bypass Qt, thread and gate cleanup.
                os._exit(73)

            def tree_item(title):
                return next(grid.tree.topLevelItem(i) for i in range(grid.tree.topLevelItemCount())
                            if grid.tree.topLevelItem(i).text(0) == title)

            def pick(title="Generated Adventure", child=False):
                workspace.tabs.setCurrentWidget(workspace.library_tab)
                item = tree_item(title)
                if child:
                    item.setExpanded(True)
                    item = item.child(0)
                grid.view_selector.setCurrentIndex(0)
                grid.tree.setCurrentItem(item)
                item.setSelected(True)
                return item

            def evidence():
                return (driver.generated.demo.journal.path.read_bytes(),
                        driver.generated.queue.store.path.read_bytes(),
                        driver.generated.reservations.store.path.read_bytes(),
                        driver.generated.demo.library_path.read_bytes())

            def navigate(title="Generated Adventure"):
                item = pick(title)
                before = evidence()
                assert workspace.review_link.isEnabled() and workspace.open_selected_review()
                assert evidence() == before
                assert workspace.tabs.currentWidget() is workspace.review_tab
                assert panel.selected().row.flag.context.version_id == item.data(0, _PREFERRED_VERSION_ROLE)
                assert panel.selected().row.flag.transfer is None
                return panel.selected()

            def prepare(unknown=False, title="Generated Adventure"):
                navigate(title)
                panel.open_button.click()
                panel.candidates.setCurrentIndex(1)
                panel.prepare_button.click()
                panel.unknown_total.setChecked(unknown)
                assert panel.visible_button.isEnabled()
                assert not panel.start_button.isEnabled() and panel.start_button.isHidden()
                initial_queue = driver.generated.queue.history()
                panel.visible_button.click()
                session = driver.session_for(panel.selected())
                review_window = driver.window_for(panel.selected())
                wait(lambda: session.status.phase=="review_ready")
                assert not session._response.served and driver.generated.queue.history() == initial_queue
                assert not window.close() and window.isVisible()
                return session, review_window

            def click(session, review_window):
                wait(lambda: review_window.view.focusProxy() is not None)
                QTest.qWait(250)
                QTest.mouseClick(review_window.view.focusProxy(), Qt.MouseButton.LeftButton,
                                 Qt.KeyboardModifier.NoModifier, QPoint(120, 150))
                wait(lambda:session.status.phase not in ("review_ready","awaiting_request"))
                assert session.status.phase=="active", session.status
                assert session._native.page() is session._page

            try:
                assert window.findChild(LibraryView) is None
                assert workspace.tabs.count()==4 and grid.tree.topLevelItemCount()==3
                assert workspace.tabs.tabText(3) == "Restart inspection"
                assert workspace.recovery.report.toPlainText() == "" and not workspace.recovery.busy
                assert not workspace.recovery.inspect_button.isEnabled()
                assert driver.generated.unchanged() and queue.table.rowCount()==0
                assert not workspace.review_link.isEnabled() and not workspace.queue_link.isEnabled()

                if case in ("light_theme", "dark_theme"):
                    # The embedded pages must remain legible regardless of the
                    # platform's light/dark palette. Verify actual widget roles.
                    assert workspace.review_scroll.widget() is panel
                    workspace.tabs.setCurrentWidget(workspace.review_tab)
                    panel.table.setCurrentCell(0, 0)
                    app.processEvents()
                    for widget, role, color in (
                        (panel.open_button, QPalette.ColorRole.ButtonText, "#f0f5ff"),
                        (panel.open_button, QPalette.ColorRole.Button, "#263c58"),
                        (panel.extraction_feedback, QPalette.ColorRole.WindowText, "#e3e9f0"),
                        (panel.table, QPalette.ColorRole.Base, "#1b2636"),
                    ):
                        assert widget.palette().color(role).name() == color
                    workspace.tabs.setCurrentWidget(workspace.queue_tab)
                    app.processEvents()
                    assert workspace.queue_status.palette().color(QPalette.ColorRole.WindowText).name() == "#e3e9f0"
                    assert queue.details.palette().color(QPalette.ColorRole.Base).name() == "#1b2636"
                    workspace.tabs.setCurrentWidget(workspace.recovery)
                    app.processEvents()
                    assert workspace.recovery.report.palette().color(QPalette.ColorRole.Base).name() == "#1b2636"
                    assert workspace.recovery.paste_button.palette().color(QPalette.ColorRole.ButtonText).name() == "#f0f5ff"
                    workspace.tabs.setCurrentWidget(workspace.review_tab)
                    window.resize(1050, 480)
                    app.processEvents()
                    assert workspace.review_scroll.verticalScrollBar().maximum() > 0
                    workspace.review_scroll.ensureWidgetVisible(panel.settle_button)
                    assert workspace.review_scroll.verticalScrollBar().value() > 0
                    assert driver.generated.unchanged() and queue.table.rowCount() == 0

                elif case == "explicit_mode":
                    assert "Generated" in window.windowTitle()
                    assert driver.generated.demo.library_path.is_relative_to(root)
                    assert not (root/"absent.sqlite3").exists()

                elif case == "list_navigation":
                    before = evidence()
                    pick("Generated Puzzle")
                    assert not workspace.review_link.isEnabled() and not workspace.open_selected_review()
                    assert workspace.tabs.currentWidget() is workspace.library_tab
                    item = pick("Generated Racing", child=True)
                    assert workspace.review_link.isEnabled()
                    item.parent().setExpanded(False)
                    assert not workspace.review_link.isEnabled() and not workspace.open_selected_review()
                    item = pick("Generated Racing", child=True)
                    assert workspace.open_selected_review()
                    assert panel.selected().row.flag.context.version_id == item.data(0,Qt.ItemDataRole.UserRole)
                    assert panel.selected().row.flag.status == "deferred"
                    assert evidence()==before
                    item = pick("Generated Adventure")
                    grid.search.setText("Generated Puzzle")
                    assert item.isHidden() and not workspace.review_link.isEnabled()
                    assert not workspace.open_selected_review()
                    grid.search.clear()
                    item = pick("Generated Adventure")
                    # Incorrect game/version pairing cannot navigate by title or console.
                    item.setData(0,_PREFERRED_VERSION_ROLE,tree_item("Generated Racing").data(0,_PREFERRED_VERSION_ROLE))
                    assert not workspace.open_selected_review()
                    assert evidence()==before

                elif case == "tile_navigation":
                    grid.view_selector.setCurrentIndex(1)
                    flagged_id = next(r.row.flag.context.version_id for r in driver.controller.capture().rows
                                      if r.row.search.target.title == "Generated Racing")
                    tile_row = next(i for i in range(grid.tiles.count())
                                    if grid.tiles.item(i).data(_DISPLAYED) == flagged_id)
                    grid.tiles.setCurrentRow(tile_row)
                    selected = grid.tiles.currentItem()
                    assert selected is not None
                    before = evidence()
                    assert workspace.open_selected_review()
                    assert panel.selected().row.flag.context.version_id==selected.data(_DISPLAYED)
                    workspace.tabs.setCurrentWidget(workspace.library_tab)
                    grid.search.setText("Generated Puzzle")
                    assert selected.isHidden() and not workspace.open_selected_review()
                    assert evidence()==before

                elif case == "changed_library":
                    path=driver.generated.demo.library_path
                    original=path.read_bytes()
                    pick()
                    try:
                        # Generated-only test: change exact source bytes without reading external data.
                        with path.open("ab") as f:
                            f.write(b"changed")
                        assert not workspace.open_selected_review()
                        assert workspace.tabs.currentWidget() is workspace.library_tab
                    finally:
                        path.write_bytes(original)
                    assert driver.generated.unchanged()

                elif case == "mixed_review_snapshot":
                    pick()
                    other = next(r for r in driver.controller.capture().rows if r.row.search.target.title=="Generated Racing")
                    original = panel.select_flag
                    def changing(flag_id):
                        result = original(flag_id)
                        driver.open_review(other)
                        return result
                    with patch.object(panel, "select_flag", side_effect=changing):
                        assert not workspace.open_selected_review()
                    assert workspace.tabs.currentWidget() is workspace.library_tab
                    assert not driver.generated.queue.history()
                    assert all(r.row.flag.transfer is None for r in driver.controller.capture().rows)

                elif case in ("native_handoff", "native_extraction", "native_source_changed",
                              "native_capacity_deferred", "native_bind_uncertain", "native_cancel_extraction",
                              "native_settlement", "native_settlement_changed", "native_settlement_ack_gap",
                              "native_settlement_uncertain", "native_settlement_failed", "native_settlement_ack_uncertain",
                              "native_async_cancel", "native_async_late_cancel", "native_async_start_refused",
                              "native_async_uncertain_stop", "native_async_worker_refused", "native_async_start_ack_lost",
                              "native_async_uncertain_start"):
                    session, review_window = prepare()
                    click(session,review_window)
                    assert not window.close()
                    panel.close_button.click()
                    wait(lambda: session._visible_view is None)
                    assert session.status.phase=="active"
                    assert not window.close()
                    assert panel.release_button.isEnabled()
                    panel.release_button.click()
                    wait(lambda:panel.verify_button.isEnabled())
                    with pytest.raises(ValueError):
                        session.capture_extraction_handoff(driver.generated.queue, **confirm)
                    panel.verify_button.click()
                    assert not workspace.queue_link.isEnabled()
                    panel.prepare_queue_button.click()
                    assert not workspace.queue_link.isEnabled() and queue.table.rowCount()==0
                    panel.enqueue_button.click()
                    assert panel.selected().row.flag.status=="extraction_queued"
                    assert queue.table.rowCount()==1 and workspace.queue_link.isEnabled()
                    before=evidence()
                    queue.kind_filter.setCurrentText("download")
                    assert queue.table.rowCount()==0
                    assert workspace.open_selected_queue_job()
                    assert workspace.tabs.currentWidget() is workspace.queue_tab
                    intent=panel.selected().row.flag.extraction_intent
                    assert queue.table.item(queue.table.currentRow(),1).text()==intent.demand.job_id
                    assert "awaiting_reservation" in queue.details.toPlainText()
                    assert evidence()==before and not driver.generated.reservations.outstanding
                    assert driver.generated.unchanged() and len(driver.generated.queue.history())==1
                    if case != "native_handoff":
                        workspace.tabs.setCurrentWidget(workspace.review_tab)
                        before=evidence()
                        assert panel.admission_button.isEnabled() and not panel.reserve_button.isEnabled()
                        if case == "native_capacity_deferred":
                            from dataclasses import replace
                            from game_archive_manager.library.storage_reservation import CapacityReading
                            driver.generated.evidence = tuple(replace(e, reading=CapacityReading(1,1))
                                for e in driver.generated.evidence)
                        panel.admission_button.click()
                        assert not panel.reserve_button.isEnabled(), panel.extraction_feedback.text()
                        assert panel.copy_recovery_button.isEnabled() and not panel.locator_saved.isEnabled()
                        assert evidence()==before and not driver.generated.reservations.outstanding
                        handoff=session._extraction_handoff
                        assert handoff.read()[1]==driver.generated.payload
                        coordinator=driver._extraction
                        with pytest.raises(PermissionError):
                            coordinator.confirm_admission(panel._admission_review, confirmed=True)
                        with pytest.raises(PermissionError):
                            coordinator.prepare_admission_recovery(panel._admission_review)
                        with pytest.raises(ValueError):
                            coordinator.confirm_admission(panel._admission_review, confirmed=True,
                                capacity_authorized=True, locator_saved=True)
                        assert coordinator._gate is None and coordinator.recovery_ticket(handoff) is None
                        ticket, saved = save_prepared_locator()
                        assert not driver.generated.reservations.outstanding and evidence() == before
                        assert coordinator.recovery_ticket(handoff) is ticket
                        with pytest.raises(PermissionError):
                            coordinator.confirm_admission(panel._admission_review, confirmed=True,
                                capacity_authorized=True, recovery_ticket=ticket)
                        with pytest.raises(ValueError):
                            coordinator.confirm_admission(panel._admission_review, confirmed=True,
                                capacity_authorized=True, recovery_ticket=clone_dataclass(ticket), locator_saved=True)
                        if original_case == "abrupt_before_admission":
                            assert len(driver.generated.queue.history()) == 1
                            abrupt_exit(ticket, saved, handoff.demand.job_id)
                        if original_case == "preadmission_attestation":
                            # A second row cannot inherit the first review,
                            # ticket or operator attestation. A fresh review of
                            # the original may re-use the same unaltered ticket.
                            prior_review = panel._admission_review
                            identity = coordinator._recovery_identities[handoff.demand.job_id]
                            flag_id = panel.selected().row.flag.flag_id
                            panel.table.setCurrentCell(1, 0)
                            assert not panel.locator_saved.isChecked() and not panel.reserve_button.isEnabled()
                            assert panel.select_flag(flag_id)
                            assert not panel.reserve_button.isEnabled() and panel._admission_ticket is None
                            panel.admission_button.click()
                            with pytest.raises(ValueError):
                                coordinator.confirm_admission(prior_review, confirmed=True,
                                    capacity_authorized=True, recovery_ticket=ticket, locator_saved=True)
                            assert not panel.reserve_button.isEnabled()
                            repeated, saved = save_prepared_locator()
                            assert repeated is ticket and coordinator._recovery_identities[handoff.demand.job_id] == identity
                            assert evidence() == before
                        if original_case in ("preadmission_missing_ticket", "preadmission_replaced_ticket",
                                             "preadmission_changed_ticket"):
                            raw = ticket.path.read_bytes()
                            if original_case == "preadmission_missing_ticket":
                                ticket.path.unlink()
                            elif original_case == "preadmission_replaced_ticket":
                                ticket.path.rename(ticket.path.with_suffix(".original"))
                                ticket.path.write_bytes(raw)
                            else:
                                ticket.path.write_bytes(raw + b" ")
                            panel.reserve_button.click()
                            assert "refused" in panel.extraction_feedback.text().casefold()
                            assert not coordinator._uncertain and coordinator.ledger_matches
                            assert evidence() == before and not driver.generated.reservations.outstanding
                            assert len(driver.generated.queue.history()) == 1
                            assert not panel.locator_saved.isChecked() and not panel.reserve_button.isEnabled()
                            panel.admission_button.click()
                            assert panel.copy_recovery_button.isEnabled()
                            panel.copy_recovery_button.click()
                            assert "refused" in panel.extraction_feedback.text().casefold()
                            assert not panel.locator_saved.isEnabled() and not panel.reserve_button.isEnabled()
                            assert evidence() == before and not driver.generated.reservations.outstanding
                            if original_case == "preadmission_missing_ticket":
                                assert not ticket.path.exists()
                            elif original_case == "preadmission_replaced_ticket":
                                assert ticket.path.with_suffix(".original").read_bytes() == raw and ticket.path.read_bytes() == raw
                            else:
                                assert ticket.path.read_bytes() == raw + b" "
                        elif case == "native_capacity_deferred":
                            panel.reserve_button.click()
                            assert "deferred" in panel.extraction_feedback.text()
                            assert evidence()==before
                            assert not driver.generated.reservations.outstanding
                            assert not panel.extraction_button.isEnabled() and coordinator.ledger_matches
                        elif case == "native_bind_uncertain":
                            if original_case == "abrupt_after_claim":
                                def exit_before_bind(transition, **kwargs):
                                    assert transition.event.action == "bind"
                                    assert len(driver.generated.reservations.outstanding) == 1
                                    assert len(driver.generated.queue.history()) == 1
                                    abrupt_exit(ticket, saved, handoff.demand.job_id)
                                with patch.object(driver.generated.queue, "confirm", side_effect=exit_before_bind):
                                    panel.reserve_button.click()
                                raise AssertionError("Abrupt binding boundary not reached.")
                            with patch.object(driver.generated.queue,"confirm",side_effect=ValueError("Generated bind interrupted")):
                                panel.reserve_button.click()
                            assert "Reconciliation required" in panel.extraction_feedback.text()
                            assert len(driver.generated.reservations.outstanding)==1
                            assert len(driver.generated.queue.history())==1
                            assert not coordinator.ledger_matches and coordinator._uncertain
                            assert not panel.admission_button.isEnabled() and not panel.extraction_button.isEnabled()
                            with pytest.raises(ValueError):
                                coordinator.preview_admission(handoff)
                            after = evidence()
                            assert panel.inspect_button.isEnabled()
                            assert panel.inspect_button.text() == "Inspect reconciliation evidence"
                            with coordinator._gate.hold():
                                panel.inspect_button.click()
                                assert "refused" in panel.extraction_feedback.text()
                            assert evidence()==after
                            panel.inspect_button.click()
                            assert "Recorded job: queued" in panel.extraction_feedback.text()
                            assert "unbound outstanding claim" in panel.extraction_feedback.text()
                            assert "no recorded attempt to inspect" in panel.extraction_feedback.text()
                            assert evidence()==after and coordinator._uncertain
                            assert not panel.settlement_button.isEnabled()
                            source = session._output.read_bytes()
                            session._output.write_bytes(b"changed generated source")
                            panel.inspect_button.click()
                            assert "refused" in panel.extraction_feedback.text()
                            assert evidence()==after and coordinator._uncertain
                            session._output.write_bytes(source)
                            panel.inspect_button.click()
                            assert "unbound outstanding claim" in panel.extraction_feedback.text()
                            assert evidence()==after
                        elif case == "native_source_changed":
                            data=session._output.read_bytes()
                            session._output.write_bytes(b"changed")
                            panel.reserve_button.click()
                            assert "refused" in panel.extraction_feedback.text()
                            assert evidence()==before and not driver.generated.reservations.outstanding
                            session._output.write_bytes(data)
                        else:
                            panel.reserve_button.click()
                            assert panel.extraction_button.isEnabled(), panel.extraction_feedback.text()
                            assert len(driver.generated.reservations.outstanding)==1
                            assert len(driver.generated.queue.history())==2
                            if original_case == "abrupt_after_binding":
                                abrupt_exit(ticket, saved, handoff.demand.job_id)
                            assert not panel.run_extraction_button.isEnabled()
                            before=evidence()
                            panel.extraction_button.click()
                            assert panel.run_extraction_button.isEnabled(), panel.extraction_feedback.text()
                            assert evidence()==before
                            with pytest.raises(PermissionError):
                                coordinator.confirm_extraction(handoff,panel._extraction_review)
                            if case in ("native_async_cancel", "native_async_late_cancel", "native_async_start_ack_lost"):
                                from threading import Event, get_ident
                                from contextlib import nullcontext
                                from game_archive_manager.library import native_extraction_controller
                                from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
                                entered, allow = Event(), Event()
                                caller = get_ident()
                                late = case == "native_async_late_cancel"
                                lost = case == "native_async_start_ack_lost"
                                controller = driver._extraction_controller
                                original = SyntheticExtraction._execute_held
                                original_start = native_extraction_controller.Thread.start
                                plan = panel._extraction_review
                                selected = panel.selected()
                                def hold_at_boundary(worker, gate, held, owner, running, start, on_progress, should_cancel):
                                    assert get_ident() != caller
                                    with pytest.raises(RuntimeError):
                                        _ = controller.activity
                                    def report(progress):
                                        on_progress(progress)
                                        if bool(progress.members_completed) == late:
                                            entered.set()
                                            if not allow.wait(10):
                                                raise TimeoutError("Test did not release generated worker boundary")
                                    return original(worker, gate, held, owner, running, start, report, should_cancel)
                                def start_then_raise(thread):
                                    original_start(thread)
                                    if thread.name == "gam-native-generated-extraction":
                                        if not entered.wait(10):
                                            raise TimeoutError("Generated worker did not claim dispatch")
                                        raise RuntimeError("Injected lost thread-start response")
                                with patch.object(SyntheticExtraction, "_execute_held", hold_at_boundary), (
                                        patch.object(native_extraction_controller.Thread, "start", start_then_raise)
                                        if lost else nullcontext()):
                                    try:
                                        panel.run_extraction_button.click()
                                        assert driver.extraction_active
                                        wait(entered.is_set)
                                        if original_case in ("abrupt_during_extraction", "abrupt_after_member"):
                                            progress = controller.activity.progress
                                            assert progress is not None
                                            assert progress.members_completed == (1 if original_case == "abrupt_after_member" else 0)
                                            abrupt_exit(ticket, saved, progress.ownership.job_id,
                                                        progress.ownership.attempt_id)
                                        if lost:
                                            assert "refused" in panel.extraction_feedback.text()
                                        wait(lambda:panel.extraction_progress.maximum()==1000
                                             and panel.extraction_progress.value()==(1000 if late else 0))
                                        assert panel.extraction_progress.value() == (1000 if late else 0)
                                        assert "Generated Adventure" in panel.extraction_activity.text()
                                        assert coordinator.busy and not panel.run_extraction_button.isEnabled()
                                        assert not panel.settlement_button.isEnabled() and not panel.inspect_button.isEnabled()
                                        assert not window.close() and window.isVisible()
                                        assert not workspace.queue_link.isEnabled() and queue.isHidden()
                                        with pytest.raises(RuntimeError):
                                            driver._extraction_controller.start(handoff, plan, confirmed=True)
                                        with pytest.raises(ValueError):
                                            driver.open_review(selected)
                                        with pytest.raises(ValueError):
                                            driver._extraction_controller.request_cancel("wrong job", confirmed=True)
                                        with pytest.raises(PermissionError):
                                            driver._extraction_controller.request_cancel(handoff.demand.job_id)
                                        # Prove the Qt event loop can dispatch while the real
                                        # extraction worker is blocked at its progress boundary.
                                        tick = []
                                        QTimer.singleShot(0, lambda:tick.append(True))
                                        wait(lambda:bool(tick))
                                        # Refresh and navigation must not wait on active
                                        # journal I/O or present stale queue evidence.
                                        with patch.object(driver.generated, "queue_view",
                                                          side_effect=AssertionError("Active worker must own queue evidence")):
                                            panel.refresh()
                                            assert not workspace.refresh_queue()
                                            workspace.tabs.setCurrentWidget(workspace.queue_tab)
                                            assert queue.isHidden()
                                            workspace.tabs.setCurrentWidget(workspace.review_tab)
                                            assert not workspace.open_selected_queue_job()
                                        workspace.tabs.setCurrentWidget(workspace.recovery)
                                        ticket = coordinator.recovery_ticket(handoff)
                                        workspace.recovery.locator.setPlainText(json.dumps(
                                            {"ticket": str(ticket.path), "sha256": ticket.sha256}))
                                        assert not workspace.recovery.inspect_button.isEnabled()
                                        assert not workspace.recovery.inspect() and not workspace.recovery.busy
                                        workspace.tabs.setCurrentWidget(workspace.review_tab)
                                        panel.table.setCurrentCell(1,0)
                                        assert "Generated Adventure" in panel.extraction_activity.text()
                                        assert panel.cancel_extraction_button.isEnabled()
                                        panel.cancel_extraction_button.click()
                                        assert "Cancellation requested" in panel.extraction_activity.text()
                                        assert not panel.cancel_extraction_button.isEnabled()
                                        assert not panel.settlement_button.isEnabled() and driver.extraction_active
                                    finally:
                                        allow.set()
                                    wait(lambda:not driver.extraction_active)
                                result = coordinator._results[handoff.demand.job_id]
                                outcome = "completed" if late else "cancelled"
                                assert result.outcome == outcome and not coordinator.busy
                                assert outcome in panel.extraction_activity.text()
                                if late:
                                    assert "recorded outcome takes precedence" in panel.extraction_activity.text()
                                    assert (result.folder/"generated.iso").read_bytes()==b"generated demonstration bytes"
                                else:
                                    assert result.folder is None and result.receipt_path is None
                                assert len(driver.generated.reservations.outstanding)==1
                                assert len(driver.generated.queue.history())==4
                                assert session._output.read_bytes()==driver.generated.payload
                                assert panel.select_flag(selected.row.flag.flag_id)
                                assert panel.settlement_button.isEnabled() and not panel.settle_button.isEnabled()
                                panel.settlement_button.click()
                                panel.stopped_writes.setChecked(True)
                                panel.settle_button.click()
                                assert driver.generated.queue.jobs[0].outcome==outcome
                                assert driver.generated.queue.jobs[0].state=="finished"
                                assert not driver.generated.reservations.outstanding
                            elif case == "native_async_start_refused":
                                # Submission failure disarms the exact token before
                                # a new review is allowed. No durable start occurred.
                                from game_archive_manager.library import native_extraction_controller
                                with patch.object(native_extraction_controller.Thread, "start",
                                                  side_effect=RuntimeError("Injected thread start failure")):
                                    panel.run_extraction_button.click()
                                assert "refused" in panel.extraction_feedback.text()
                                assert not driver.extraction_active and not coordinator.busy
                                assert coordinator.ledger_matches and evidence()==before
                                assert panel.extraction_button.isEnabled() and not panel.run_extraction_button.isEnabled()
                                panel.extraction_button.click()
                                panel.run_extraction_button.click()
                                wait(lambda:not driver.extraction_active)
                                assert coordinator._results[handoff.demand.job_id].outcome=="completed"
                            elif case in ("native_async_uncertain_start", "native_async_uncertain_stop", "native_async_worker_refused"):
                                from game_archive_manager.library.cooperative_worker_gate import _WorkerSession
                                uncertain = case != "native_async_worker_refused"
                                lost_start = case == "native_async_uncertain_start"
                                original_stop = _WorkerSession.stop
                                original_start = _WorkerSession.start_engine_reviewed
                                def commit_then_raise(held, *args, **kwargs):
                                    original_stop(held, *args, **kwargs)
                                    raise OSError("Injected lost stop response")
                                def start_commit_then_raise(held, *args, **kwargs):
                                    original_start(held, *args, **kwargs)
                                    raise OSError("Injected lost durable start response")
                                ctx = (patch.object(_WorkerSession, "start_engine_reviewed", start_commit_then_raise)
                                       if lost_start else patch.object(_WorkerSession, "stop", commit_then_raise) if uncertain
                                       else coordinator._gate.hold())
                                with ctx:
                                    panel.run_extraction_button.click()
                                    wait(lambda:not driver.extraction_active)
                                assert "refused" in panel.extraction_feedback.text()
                                assert not coordinator.busy and coordinator._uncertain == uncertain
                                assert not panel.settlement_button.isEnabled()
                                assert len(driver.generated.reservations.outstanding)==1
                                assert len(driver.generated.queue.history()) == (3 if lost_start else 4 if uncertain else 2)
                                if uncertain:
                                    assert "Reconciliation required" in panel.extraction_feedback.text()
                                    assert not panel.extraction_button.isEnabled()
                                    after = evidence()
                                    expected = coordinator._expected_history
                                    exact_flag = panel.selected().row.flag.flag_id
                                    assert panel.inspect_button.isEnabled()
                                    panel.table.setCurrentCell(1,0)
                                    assert not panel.inspect_button.isEnabled()
                                    assert panel.select_flag(exact_flag)
                                    with pytest.raises(ValueError):
                                        coordinator.inspect_uncertain(None)
                                    panel.inspect_button.click()
                                    msg = panel.extraction_feedback.text()
                                    assert ("Recorded job: started" if lost_start else "Recorded job: stopped (completed)") in msg
                                    assert "matching outstanding claim" in msg
                                    assert ("review_required" if lost_start else "validated_complete") in msg
                                    assert "no claim release" in msg
                                    assert evidence()==after and coordinator._expected_history==expected
                                    assert coordinator._uncertain and not panel.settlement_button.isEnabled()
                                    with pytest.raises(ValueError):
                                        coordinator.preview_settlement(handoff)
                                    if not lost_start:
                                        from game_archive_manager.library.cooperative_worker_gate import AttemptOwnership
                                        from game_archive_manager.library.extraction_recovery import _folder
                                        job = driver.generated.queue.jobs[0]
                                        output = _folder(coordinator._gate, AttemptOwnership(
                                            job.demand.job_id, job.reservation_id, job.attempt_id))/"generated.iso"
                                        original = output.read_bytes()
                                        output.write_bytes(b"changed generated bytes")
                                        panel.inspect_button.click()
                                        assert "review_required" in panel.extraction_feedback.text()
                                        assert evidence()==after and coordinator._uncertain
                                        output.write_bytes(original)
                                        panel.inspect_button.click()
                                        assert "validated_complete" in panel.extraction_feedback.text()
                                        assert evidence()==after
                                else:
                                    assert evidence()==before and panel.extraction_button.isEnabled()
                            elif case in ("native_cancel_extraction", "native_settlement_failed"):
                                failed = case == "native_settlement_failed"
                                def fail_after_member(progress):
                                    if progress.members_completed:
                                        raise OSError("Injected failure after generated member publication")
                                result = coordinator.confirm_extraction(handoff,panel._extraction_review,
                                    confirmed=True,should_cancel=None if failed else lambda _: True,
                                    on_progress=fail_after_member if failed else None)
                                panel.refresh()
                                outcome = "failed" if failed else "cancelled"
                                assert result.outcome == outcome and result.receipt_path is None
                                if failed:
                                    assert result.error and (result.folder/"generated.iso").read_bytes() == b"generated demonstration bytes"
                                else:
                                    assert result.folder is None
                                assert len(driver.generated.reservations.outstanding)==1
                                assert len(driver.generated.queue.history())==4
                                assert coordinator.inspect(handoff).status=="review_required"
                                assert session._output.read_bytes()==driver.generated.payload
                                before = evidence()
                                assert panel.settlement_button.isEnabled()
                                panel.settlement_button.click()
                                review = panel._settlement_review
                                assert review.job.outcome == outcome and review.inspection.status == "review_required"
                                assert "No output is certified complete" in panel.extraction_feedback.text()
                                assert not panel.settle_button.isEnabled() and evidence() == before
                                with pytest.raises(PermissionError):
                                    coordinator.confirm_settlement(review, confirmed=True)
                                if failed:
                                    # An altered source is not an independently
                                    # verified stopped attempt, even when failed.
                                    source = session._output.read_bytes()
                                    session._output.write_bytes(b"changed source")
                                    panel.stopped_writes.setChecked(True)
                                    panel.settle_button.click()
                                    assert "refused" in panel.extraction_feedback.text() and evidence() == before
                                    session._output.write_bytes(source)
                                    panel.settlement_button.click()
                                    assert panel._settlement_review is not None, panel.extraction_feedback.text()
                                panel.stopped_writes.setChecked(True)
                                panel.settle_button.click()
                                assert f"settled as {outcome}, not completed" in panel.extraction_feedback.text()
                                assert not driver.generated.reservations.outstanding
                                job = driver.generated.queue.jobs[0]
                                assert job.state == "finished" and job.outcome == outcome and job.release_revision == 2
                                assert coordinator.inspect(handoff).status == "review_required"
                                assert not panel.settlement_button.isEnabled()
                                assert session._output.read_bytes() == driver.generated.payload
                                if failed:
                                    assert (result.folder/"generated.iso").read_bytes() == b"generated demonstration bytes"
                                assert evidence()[0] == before[0] and evidence()[3] == before[3]
                                assert workspace.open_selected_queue_job()
                                assert "terminal" in queue.details.toPlainText()
                            else:
                                panel.run_extraction_button.click()
                                wait(lambda:not driver.extraction_active)
                                assert panel.inspect_button.isEnabled(), panel.extraction_feedback.text()
                                result=coordinator._results[handoff.demand.job_id]
                                assert result.outcome=="completed", result
                                assert (result.folder/"generated.iso").read_bytes()==b"generated demonstration bytes"
                                assert result.receipt_path.is_file()
                                assert session._output.read_bytes()==driver.generated.payload
                                assert len(driver.generated.queue.history())==4
                                assert len(driver.generated.reservations.outstanding)==1
                                assert driver.generated.demo.library_unchanged()
                                before=evidence()
                                panel.inspect_button.click()
                                assert "validated_complete" in panel.extraction_feedback.text()
                                assert evidence()==before
                                from game_archive_manager.library.extraction_recovery import inspect_extraction
                                assert inspect_extraction(coordinator._gate,result.ownership,driver.generated.payload, **dev).status=="review_required"
                                if original_case == "abrupt_after_stop":
                                    abrupt_exit(ticket, saved, handoff.demand.job_id, result.ownership.attempt_id)
                                if case == "native_extraction":
                                    source_bytes = session._output.read_bytes()
                                    session._output.write_bytes(b"changed source")
                                    panel.inspect_button.click()
                                    assert "review_required" in panel.extraction_feedback.text()
                                    session._output.write_bytes(source_bytes)
                                    (result.folder/"generated.iso").write_bytes(b"changed output")
                                    panel.inspect_button.click()
                                    assert "review_required" in panel.extraction_feedback.text()
                                    assert evidence()==before
                                else:
                                    from dataclasses import replace
                                    from game_archive_manager.library.cooperative_worker_gate import (
                                        _WorkerSession, WorkerBusyError)
                                    assert panel.settlement_button.isEnabled() and not panel.settle_button.isEnabled()
                                    panel.settlement_button.click()
                                    review = panel._settlement_review
                                    assert review.release_pending and review.inspection.status == "validated_complete"
                                    assert evidence() == before and not panel.settle_button.isEnabled()
                                    with pytest.raises(PermissionError):
                                        coordinator.confirm_settlement(review, confirmed=True)
                                    with pytest.raises(ValueError):
                                        coordinator.confirm_settlement(replace(review), writes_stopped=True, confirmed=True)
                                    assert evidence() == before
                                    if case == "native_settlement_changed":
                                        output = result.folder/"generated.iso"
                                        output.write_bytes(b"modified generated output")
                                        panel.stopped_writes.setChecked(True)
                                        panel.settle_button.click()
                                        assert "refused" in panel.extraction_feedback.text()
                                        assert evidence() == before and len(driver.generated.reservations.outstanding) == 1
                                        output.write_bytes(b"generated demonstration bytes")
                                        # The next preview is fresh and the verified file
                                        # identity has remained the same.
                                        panel.settlement_button.click()
                                        assert panel._settlement_review is not None, panel.extraction_feedback.text()
                                        session._output.write_bytes(b"modified generated source")
                                        panel.stopped_writes.setChecked(True)
                                        panel.settle_button.click()
                                        assert "refused" in panel.extraction_feedback.text() and evidence() == before
                                        assert len(driver.generated.reservations.outstanding) == 1
                                    elif case in ("native_settlement_uncertain", "native_settlement_ack_uncertain"):
                                        ack_lost = case == "native_settlement_ack_uncertain"
                                        method = "acknowledge_release" if ack_lost else "release_stopped"
                                        original = getattr(_WorkerSession, method)
                                        def commit_then_raise(held, *args, **kwargs):
                                            original(held, *args, **kwargs)
                                            if original_case == "abrupt_after_release":
                                                assert not driver.generated.reservations.outstanding
                                                assert driver.generated.queue.jobs[0].state == "stopped"
                                                abrupt_exit(ticket, saved, handoff.demand.job_id,
                                                            driver.generated.queue.jobs[0].attempt_id)
                                            raise OSError("Injected uncertain settlement response")
                                        with patch.object(_WorkerSession, method, commit_then_raise):
                                            panel.stopped_writes.setChecked(True)
                                            panel.settle_button.click()
                                        assert coordinator._uncertain and not panel.settlement_button.isEnabled()
                                        assert len(driver.generated.reservations.history()) == 2
                                        assert len(driver.generated.queue.history()) == (5 if ack_lost else 4)
                                        assert "Reconciliation required" in panel.extraction_feedback.text()
                                        after = evidence()
                                        assert panel.inspect_button.isEnabled()
                                        panel.inspect_button.click()
                                        assert ("Recorded job: finished (completed)" if ack_lost else
                                                "Recorded job: stopped (completed)") in panel.extraction_feedback.text()
                                        assert ("recorded release acknowledged" if ack_lost else
                                                "recorded release, acknowledgement pending") in panel.extraction_feedback.text()
                                        assert "validated_complete" in panel.extraction_feedback.text()
                                        assert evidence()==after and coordinator._uncertain
                                        assert not panel.settle_button.isEnabled()
                                    else:
                                        if case == "native_settlement_ack_gap":
                                            with patch.object(_WorkerSession, "acknowledge_release",
                                                              side_effect=OSError("Injected acknowledgement failure")):
                                                panel.stopped_writes.setChecked(True)
                                                panel.settle_button.click()
                                            assert coordinator.ledger_matches
                                            assert panel.inspect_button.text() == "Inspect generated output"
                                            with pytest.raises(ValueError):
                                                coordinator.inspect_uncertain(handoff)
                                            assert not driver.generated.reservations.outstanding
                                            assert len(driver.generated.reservations.history()) == 2
                                            assert len(driver.generated.queue.history()) == 4
                                            panel.settlement_button.click()
                                            assert panel._settlement_review is not None
                                            assert not panel._settlement_review.release_pending
                                            assert not panel.stopped_writes.isChecked()
                                        else:
                                            with coordinator._gate.hold():
                                                with pytest.raises(WorkerBusyError):
                                                    coordinator.confirm_settlement(review, writes_stopped=True, confirmed=True)
                                            assert evidence() == before
                                            panel.settlement_button.click()
                                        panel.stopped_writes.setChecked(True)
                                        assert panel.settle_button.isEnabled()
                                        panel.settle_button.click()
                                        assert "job finished" in panel.extraction_feedback.text(), panel.extraction_feedback.text()
                                        assert not panel.settlement_button.isEnabled() and not panel.settle_button.isEnabled()
                                        assert not driver.generated.reservations.outstanding
                                        assert len(driver.generated.reservations.history()) == 2
                                        assert len(driver.generated.queue.history()) == 5
                                        assert driver.generated.queue.jobs[0].state == "finished"
                                        assert driver.generated.queue.jobs[0].release_revision == 2
                                        assert coordinator.inspect(handoff).status == "validated_complete"
                                        assert (result.folder/"generated.iso").read_bytes() == b"generated demonstration bytes"
                                        assert session._output.read_bytes() == driver.generated.payload
                                        assert evidence()[0] == before[0] and evidence()[3] == before[3]
                                        assert workspace.open_selected_queue_job()
                                        assert "terminal" in queue.details.toPlainText()
                                        after = evidence()
                                        with pytest.raises(ValueError):
                                            coordinator.preview_settlement(handoff)
                                        with pytest.raises(ValueError):
                                            coordinator.confirm_settlement(review, writes_stopped=True, confirmed=True)
                                        assert evidence() == after

                elif case == "stale_native_close":
                    from dataclasses import replace
                    session, review_window = prepare()
                    stale = panel.selected()
                    assert stale.can_close and stale.callback.request is session._request_handle
                    click(session, review_window)
                    current = next(row for row in driver.controller.capture().rows
                                   if row.row.flag.flag_id == stale.row.flag.flag_id)
                    assert current != stale and current.callback.request is stale.callback.request
                    before = evidence()
                    wrong_store = replace(stale, row=replace(stale.row, store_id="wrong store"))
                    wrong_context = replace(stale, row=replace(stale.row,
                        flag=replace(stale.row.flag, context=replace(stale.row.flag.context,
                            game_id="wrong game"))))
                    for forged in (wrong_store, wrong_context):
                        with pytest.raises(ValueError):
                            driver.close_review(forged)
                        assert evidence() == before and session.review_open
                    # Deterministically exercise the stale display through the
                    # same driver invoked by the main review's Close button.
                    driver.close_review(stale)
                    wait(lambda:session._visible_view is None)
                    assert not session.review_open and session.status.phase == "active"
                    assert not driver.generated.queue.history()
                    assert not driver.generated.reservations.outstanding
                    panel.refresh()
                    assert panel.release_button.isEnabled()
                    panel.release_button.click()
                    wait(lambda:session.status.phase == "completed")
                    assert not driver.generated.queue.history() and driver.generated.unchanged()

                elif case == "unknown_length_cancel":
                    session, review_window = prepare(unknown=True)
                    click(session,review_window)
                    assert session.status.reported_total_bytes is None and session._native.totalBytes()<=0
                    panel.close_button.click()
                    wait(lambda:session._visible_view is None)
                    panel.cancel_button.click()
                    wait(lambda:session.status.phase=="cancelled")
                    assert not driver.generated.queue.history()
                    assert not workspace.queue_link.isEnabled() and driver.generated.unchanged()

                elif case == "candidate_selection_refresh":
                    navigate()
                    panel.open_button.click()
                    panel.candidates.setCurrentIndex(1)
                    candidate = panel.candidates.currentData()
                    before = evidence()
                    panel.refresh()
                    assert panel.candidates.currentData() == candidate
                    workspace.tabs.setCurrentWidget(workspace.library_tab)
                    workspace.tabs.setCurrentWidget(workspace.review_tab)
                    assert panel.candidates.currentData() == candidate and evidence() == before
                    navigate("Generated Racing")
                    assert panel.candidates.currentIndex() == -1
                    navigate()
                    assert panel.candidates.currentIndex() == -1
                    assert evidence() == before

                elif case in ("two_job_navigation", "native_fifo", "native_settlement_two_jobs",
                              "native_settlement_cancelled_next"):
                    exact_jobs = []
                    for title in ("Generated Adventure", "Generated Racing"):
                        session, review_window = prepare(title=title)
                        click(session, review_window)
                        panel.close_button.click()
                        wait(lambda: session._visible_view is None)
                        panel.release_button.click()
                        wait(lambda:panel.verify_button.isEnabled())
                        panel.verify_button.click()
                        panel.prepare_queue_button.click()
                        panel.enqueue_button.click()
                        exact_jobs.append(panel.selected().row.flag.extraction_intent.demand.job_id)
                        assert workspace.open_selected_queue_job()
                        assert queue.table.item(queue.table.currentRow(), 1).text() == exact_jobs[-1]
                    assert len(set(exact_jobs)) == 2 and queue.table.rowCount() == 2
                    before=evidence()
                    workspace.tabs.setCurrentWidget(workspace.review_tab)
                    panel.table.setCurrentCell(0,0)
                    assert workspace.open_selected_queue_job()
                    assert queue.table.item(queue.table.currentRow(),1).text()==exact_jobs[0]
                    assert evidence()==before and not driver.generated.reservations.outstanding
                    assert len(driver.generated.queue.history())==2
                    if case == "native_fifo":
                        workspace.tabs.setCurrentWidget(workspace.review_tab)
                        panel.table.setCurrentCell(1,0)
                        assert panel.selected().row.flag.extraction_intent.demand.job_id==exact_jobs[1]
                        panel.admission_button.click()
                        save_prepared_locator()
                        panel.reserve_button.click()
                        assert panel.extraction_button.isEnabled()
                        before=evidence()
                        panel.extraction_button.click()
                        assert "FIFO" in panel.extraction_feedback.text()
                        assert evidence()==before
                        assert not panel.run_extraction_button.isEnabled()
                        assert len(driver.generated.reservations.outstanding)==1
                    elif case in ("native_settlement_two_jobs", "native_settlement_cancelled_next"):
                        workspace.tabs.setCurrentWidget(workspace.review_tab)
                        for i, job_id in enumerate(exact_jobs):
                            panel.table.setCurrentCell(i,0)
                            assert panel.selected().row.flag.extraction_intent.demand.job_id == job_id
                            panel.admission_button.click()
                            save_prepared_locator()
                            panel.reserve_button.click()
                            panel.extraction_button.click()
                            cancelled = case == "native_settlement_cancelled_next" and i == 0
                            if cancelled:
                                coordinator = driver._extraction
                                handoff = driver._session(panel.selected())._extraction_handoff
                                outcome = coordinator.confirm_extraction(handoff, panel._extraction_review,
                                    confirmed=True, should_cancel=lambda _: True)
                                assert outcome.outcome == "cancelled" and outcome.folder is None
                                panel.refresh()
                                assert driver.generated.queue_view().plan.blockers
                            else:
                                panel.run_extraction_button.click()
                                wait(lambda:not driver.extraction_active)
                            assert panel.settlement_button.isEnabled(), panel.extraction_feedback.text()
                            panel.settlement_button.click()
                            assert panel._settlement_review is not None, panel.extraction_feedback.text()
                            # A different row cannot inherit the reviewed claim or attestation.
                            panel.stopped_writes.setChecked(True)
                            panel.table.setCurrentCell(1-i,0)
                            assert not panel.stopped_writes.isChecked() and not panel.settle_button.isEnabled()
                            panel.table.setCurrentCell(i,0)
                            assert not panel.settle_button.isEnabled()
                            panel.settlement_button.click()
                            panel.stopped_writes.setChecked(True)
                            panel.settle_button.click()
                            expected = "settled as cancelled, not completed" if cancelled else "job finished"
                            assert expected in panel.extraction_feedback.text(), panel.extraction_feedback.text()
                            assert not driver.generated.reservations.outstanding
                            assert not driver.generated.queue_view().plan.blockers
                        assert len(driver.generated.reservations.history()) == 4
                        assert len(driver.generated.queue.history()) == 10
                        assert {j.state for j in driver.generated.queue.jobs} == {"finished"}
                        expected_outcomes = ({"cancelled", "completed"} if case == "native_settlement_cancelled_next"
                                             else {"completed"})
                        assert {j.outcome for j in driver.generated.queue.jobs} == expected_outcomes

                elif case == "queue_snapshot_refusal":
                    with patch.object(driver.generated, "queue_view", side_effect=ValueError("Unavailable")):
                        assert not workspace.refresh_queue() and queue.isHidden()
                        assert "unavailable" in workspace.queue_status.text().casefold()
                    assert workspace.refresh_queue() and not queue.isHidden()
                    before=evidence()
                    assert not workspace.open_selected_queue_job() and evidence()==before
                else:
                    raise AssertionError(case)
                if restart:
                    workspace.tabs.setCurrentWidget(workspace.review_tab)
                    assert panel.select_flag(session._extraction_handoff.evidence.flag_id)
                    ticket = coordinator.recovery_ticket(handoff)
                    assert ticket is not None and panel.copy_recovery_button.isEnabled()
                    panel.copy_recovery_button.click()
                    locator = json.loads(app.clipboard().text())
                    assert locator == {"ticket": str(ticket.path), "sha256": ticket.sha256}
                    tracked_paths = [driver.generated.demo.journal.path, driver.generated.queue.store.path,
                                     driver.generated.reservations.store.path, driver.generated.demo.library_path,
                                     coordinator._gate.store.path, session._output, ticket.path]
                    command = [sys.executable, "-B", "-m", "game_archive_manager.library.native_restart_recovery",
                               "--development-mode", "--ticket", locator["ticket"], "--sha256", locator["sha256"]]

                    def inspect_process(cmd=command, expected=0):
                        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                        assert result.returncode == expected, result.stdout + result.stderr
                        return json.loads(result.stdout) if expected == 0 else result.stderr

                    tracked = tuple(p.read_bytes() for p in tracked_paths)
                    held_review = (inspect_process()["acknowledgement_review_sha256"]
                                   if restart_case == "restart_release_gap" else None)
                    with coordinator._gate.hold():
                        assert "gate" in inspect_process(expected=2).casefold()
                        if held_review is not None:
                            assert "gate" in inspect_process(command + ["--acknowledge-release",
                                "--review-sha256", held_review, "--writes-stopped"], expected=2).casefold()
                        if original_case == "restart_ui_unbound":
                            workspace.tabs.setCurrentWidget(workspace.recovery)
                            workspace.recovery.paste_button.click()
                            workspace.recovery.inspect_button.click()
                            assert workspace.recovery.busy
                            wait(lambda: not workspace.recovery.busy)
                            assert "gate" in workspace.recovery.status.text().casefold()
                            assert not workspace.recovery.report.toPlainText()
                            workspace.tabs.setCurrentWidget(workspace.review_tab)
                    assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                if case in ("native_extraction", "native_cancel_extraction", "native_fifo",
                            "native_settlement", "native_settlement_changed", "native_settlement_ack_gap",
                            "native_settlement_two_jobs", "native_settlement_failed", "native_settlement_cancelled_next",
                            "native_async_cancel", "native_async_late_cancel", "native_async_start_refused",
                            "native_async_worker_refused", "native_async_start_ack_lost"):
                    assert driver._extraction.ledger_matches
                elif case in ("native_bind_uncertain", "native_settlement_uncertain", "native_async_uncertain_stop",
                              "native_async_uncertain_start", "native_settlement_ack_uncertain"):
                    assert driver.generated.demo.library_unchanged() and driver._extraction._uncertain
                else:
                    assert driver.generated.unchanged()
            finally:
                # Explicit cleanup in the same owner thread. Never silently remove
                # a profile with a visible page or a request that is still writing.
                for visible in list(driver._windows.values()):
                    if isValid(visible):
                        visible.close()
                drain()
                for native in list(driver._sessions.values()):
                    if native.status.phase == "active":
                        native.cancel(**confirm)
                    wait(lambda:native.can_dispose)
                if driver.extraction_active:
                    panel.request_extraction_cancel()
                    wait(lambda:not driver.extraction_active)
                assert window.close()
                window.deleteLater()
                drain()
            if restart:
                # The original Qt driver and stores are now closed. A fresh
                # interpreter uses only the copied locator, never a live handle.
                if restart_case == "restart_release_before_stop":
                    # Simulate an out-of-order release in this disposable journal.
                    # Both histories replay and the completed bytes still verify,
                    # but the release was already visible at the durable stop.
                    import sqlite3
                    from contextlib import closing
                    prior = inspect_process()
                    assert prior["acknowledgement_review_sha256"]
                    with closing(sqlite3.connect(tracked_paths[1])) as db, db:
                        revision, raw = db.execute(
                            "SELECT revision, payload_json FROM job_history ORDER BY revision DESC LIMIT 1"
                        ).fetchone()
                        stop = json.loads(raw)
                        assert stop["action"] == "stop" and stop["ledger_revision"] == 1
                        stop["ledger_revision"] = prior["reservation_revision"]
                        db.execute("UPDATE job_history SET payload_json=? WHERE revision=?",
                                   (json.dumps(stop, sort_keys=True, separators=(",", ":")), revision))
                    tracked = tuple(p.read_bytes() for p in tracked_paths)
                    assert "review changed or unavailable" in inspect_process(
                        command + ["--acknowledge-release", "--writes-stopped",
                                   "--review-sha256", prior["acknowledgement_review_sha256"]], expected=2)
                report = inspect_process()
                _, state, claim, output_status = restart
                assert report["job"]["state"] == state
                assert report["claim_status"] == claim
                assert (None if report["inspection"] is None else report["inspection"]["status"]) == output_status
                review_sha = report["acknowledgement_review_sha256"]
                if restart_case == "restart_release_gap":
                    assert isinstance(review_sha, str) and len(review_sha) == 64
                else:
                    assert review_sha is None
                    if not ui_restart:
                        assert "review changed or unavailable" in inspect_process(
                            command + ["--acknowledge-release", "--review-sha256", "0"*64, "--writes-stopped"], expected=2)
                if restart_case in ("restart_cancelled", "restart_failed"):
                    assert report["job"]["outcome"] == restart_case.removeprefix("restart_")
                assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                if original_case == "restart_finished":
                    assert report["job"]["outcome"] == "completed"
                    output = Path(report["inspection"]["folder"]) / "generated.iso"
                    original = output.read_bytes()
                    output.write_bytes(b"changed generated output")
                    assert inspect_process()["inspection"]["status"] == "review_required"
                    output.write_bytes(original)
                    assert inspect_process()["inspection"]["status"] == "validated_complete"
                    source = tracked_paths[-2]
                    raw = source.read_bytes()
                    source.write_bytes(b"changed generated source")
                    assert "refused" in inspect_process(expected=2).casefold()
                    source.write_bytes(raw)
                    assert "digest mismatch" in inspect_process(command[:-1] + ["0"*64], expected=2)
                    raw = ticket.path.read_bytes()
                    ticket.path.write_bytes(raw + b" ")
                    assert "digest mismatch" in inspect_process(expected=2)
                    ticket.path.write_bytes(raw)
                    assert "temporary fixture" in inspect_process(command[:6] + [str(root.parent.parent / "not-a-ticket.json"),
                                                                                 "--sha256", ticket.sha256], expected=2)
                    assert inspect_process()["inspection"]["status"] == "validated_complete"
                assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                if ui_restart:
                    # Reopen the archive manager with a completely separate
                    # generated library; the inspection process must use only
                    # the locator copied from the previously closed window.
                    fresh = MainWindow(generated_acquisition_mode=True)
                    fresh.show()
                    ws = fresh.acquisition_workspace
                    recovery = ws.recovery
                    fresh_paths = (ws.driver.generated.demo.library_path,
                                   ws.driver.generated.demo.journal.path,
                                   ws.driver.generated.queue.store.path,
                                   ws.driver.generated.reservations.store.path)
                    fresh_before = tuple(p.read_bytes() for p in fresh_paths)
                    try:
                        ws.tabs.setCurrentWidget(recovery)
                        app.processEvents()
                        assert not recovery.inspect_button.isEnabled()
                        assert not recovery.report.toPlainText() and not recovery.busy
                        recovery.paste_button.click()
                        assert json.loads(recovery.locator.toPlainText()) == locator
                        assert recovery.inspect_button.isEnabled()
                        recovery.inspect_button.click()
                        assert recovery.busy and recovery.locator.isReadOnly()
                        assert not recovery.inspect() and not recovery.paste_button.isEnabled()
                        assert all(not ws.tabs.isTabEnabled(ws.tabs.indexOf(page))
                                   for page in (ws.library_tab, ws.review_tab, ws.queue_tab))
                        assert not fresh.close() and fresh.isVisible()
                        assert not ws.open_selected_review() and not ws.open_selected_queue_job()
                        assert not ws.refresh_queue() and ws.queue.isHidden()
                        wait(lambda: not recovery.busy)
                        assert all(ws.tabs.isTabEnabled(ws.tabs.indexOf(page))
                                   for page in (ws.library_tab, ws.review_tab, ws.queue_tab))
                        assert recovery.inspect_button.isEnabled() and not recovery.locator.isReadOnly()
                        text = recovery.report.toPlainText()
                        assert "Historical observation" in recovery.status.text(), recovery.status.text()
                        assert "Recorded state: " + state in text
                        assert "Logical claim: " + claim in text
                        if restart_case == "restart_release_before_stop":
                            assert "Acknowledgement is blocked." in text
                        assert "Job: " + report["job"]["demand"]["job_id"] in text
                        assert "Output inspection: " + (output_status or "no recorded extraction attempt") in text
                        assert "Recorded outcome: " + (report["job"]["outcome"] or "none") in text
                        assert "Job revision: " + str(report["job_revision"]) in text
                        assert "Reservation revision: " + str(report["reservation_revision"]) in text
                        assert "Saved SHA-256: " + locator["sha256"] in text
                        assert "No release, settlement, resumption or file removal authorized." in text
                        assert recovery.stopped_writes.isEnabled() == (restart_case == "restart_release_gap")
                        assert not recovery.acknowledge_button.isEnabled() and not recovery.acknowledge()
                        if original_case == "restart_ui_acknowledge":
                            args = ["--acknowledge-release", "--review-sha256", review_sha]
                            assert "attestation" in inspect_process(command + args, expected=2)
                            assert "review changed or unavailable" in inspect_process(
                                command + ["--acknowledge-release", "--review-sha256", "0"*64,
                                           "--writes-stopped"], expected=2)
                            # A source change or output change after review must
                            # refuse without changing queue/capacity history.
                            source = tracked_paths[-2]
                            source_raw = source.read_bytes()
                            source.write_bytes(b"changed generated source")
                            assert "refused" in inspect_process(
                                command + args + ["--writes-stopped"], expected=2).casefold()
                            source.write_bytes(source_raw)
                            assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                            out = Path(report["inspection"]["folder"]) / "generated.iso"
                            raw = out.read_bytes()
                            out.write_bytes(b"changed generated output")
                            recovery.stopped_writes.setChecked(True)
                            assert recovery.acknowledge_button.isEnabled()
                            recovery.acknowledge_button.click()
                            assert recovery.busy
                            wait(lambda: not recovery.busy)
                            assert "not confirmed" in recovery.status.text()
                            assert not recovery.acknowledge_button.isEnabled()
                            assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                            out.write_bytes(raw)
                            recovery.inspect_button.click()
                            wait(lambda: not recovery.busy)
                            assert recovery.stopped_writes.isEnabled()
                            # Editing even a valid locator discards prior review.
                            recovery.stopped_writes.setChecked(True)
                            recovery.locator.setPlainText(json.dumps(locator) + " ")
                            assert not recovery.acknowledge_button.isEnabled()
                            assert not recovery.stopped_writes.isChecked()
                            recovery.inspect_button.click()
                            wait(lambda: not recovery.busy)
                            recovery.stopped_writes.setChecked(True)
                            before_backups = set(tracked_paths[1].parent.glob("pre_job.*.sqlite3"))
                            recovery.acknowledge_button.click()
                            assert recovery.busy and not recovery.acknowledge_button.isEnabled()
                            assert not fresh.close()
                            wait(lambda: not recovery.busy)
                            assert "Existing release acknowledged" in recovery.status.text(), recovery.status.text()
                            assert "Recorded state: finished" in recovery.report.toPlainText()
                            assert not recovery.stopped_writes.isEnabled() and not recovery.acknowledge()
                            finished = inspect_process()
                            assert finished["job"]["state"] == "finished"
                            assert finished["job"]["outcome"] == "completed"
                            assert finished["job_revision"] == report["job_revision"] + 1
                            assert finished["reservation_revision"] == report["reservation_revision"]
                            assert finished["inspection"] == report["inspection"]
                            assert finished["acknowledgement_review_sha256"] is None
                            assert "review changed or unavailable" in inspect_process(
                                command + args + ["--writes-stopped"], expected=2)
                            assert out.read_bytes() == raw
                            assert all(p.read_bytes() == old for i, (p, old) in
                                       enumerate(zip(tracked_paths, tracked)) if i != 1)
                            assert tracked_paths[1].read_bytes() != tracked[1]
                            backups = set(tracked_paths[1].parent.glob("pre_job.*.sqlite3")) - before_backups
                            assert len(backups) == 1
                            import sqlite3
                            from contextlib import closing
                            def history_rows(path):
                                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                                    return db.execute("SELECT revision, payload_json, recorded_at FROM job_history ORDER BY revision").fetchall()
                            history = history_rows(tracked_paths[1])
                            assert history_rows(backups.pop()) == history[:-1]
                            assert json.loads(history[-1][1])["action"] == "ack_release"
                            tracked = tuple(p.read_bytes() for p in tracked_paths)
                        if original_case == "restart_ui_finished":
                            from game_archive_manager.library import native_restart_recovery_panel as recovery_module
                            def inspect_locator(value, success=True):
                                recovery.locator.setPlainText(json.dumps(value))
                                assert not recovery.report.toPlainText()
                                previous = recovery.busy
                                recovery.inspect_button.click()
                                assert not previous and recovery.busy
                                wait(lambda: not recovery.busy)
                                assert bool(recovery.report.toPlainText()) == success, recovery.status.text()
                                return recovery.report.toPlainText() if success else recovery.status.text()

                            recovery.locator.setPlainText('{"ticket":"bad","ticket":"bad","sha256":"bad"}')
                            recovery.inspect_button.click()
                            assert "Duplicate" in recovery.status.text() and not recovery.busy
                            assert not recovery.report.toPlainText()
                            recovery.locator.setPlainText("x" * 8193)
                            assert not recovery.inspect() and "bounded" in recovery.status.text()
                            assert "digest mismatch" in inspect_locator({**locator, "sha256": "0"*64}, False)
                            source = tracked_paths[-2]
                            source_bytes = source.read_bytes()
                            source.write_bytes(b"changed generated source")
                            assert "refused" in inspect_locator(locator, False).casefold()
                            source.write_bytes(source_bytes)
                            out = Path(report["inspection"]["folder"]) / "generated.iso"
                            outbytes = out.read_bytes()
                            out.write_bytes(b"changed generated output")
                            assert "Output inspection: review_required" in inspect_locator(locator)
                            out.write_bytes(outbytes)
                            assert "Output inspection: validated_complete" in inspect_locator(locator)
                            raw = ticket.path.read_bytes()
                            ticket.path.write_bytes(raw + b" ")
                            assert "digest mismatch" in inspect_locator(locator, False)
                            ticket.path.write_bytes(raw)
                            assert "temporary fixture" in inspect_locator(
                                {**locator, "ticket": str(root.parent.parent / "not-a-ticket.json")}, False)
                            recovery.locator.setPlainText(json.dumps(locator))
                            from unittest.mock import patch as patch_process
                            with patch_process.object(recovery_module.sys, "executable", str(root/"missing-python")):
                                recovery.inspect_button.click()
                                wait(lambda: not recovery.busy)
                            assert "Could not start" in recovery.status.text() and not recovery.report.toPlainText()
                            with patch_process.object(recovery_module, "_TIMEOUT_MS", 1):
                                recovery.inspect_button.click()
                                wait(lambda: not recovery.busy)
                            assert "timed out" in recovery.status.text() and not recovery.report.toPlainText()
                            recovery.inspect_button.click()
                            assert recovery.busy
                            recovery.locator.setPlainText(json.dumps({**locator, "sha256": "1"*64}))
                            wait(lambda: not recovery.busy)
                            assert "changed during inspection" in recovery.status.text()
                            assert not recovery.report.toPlainText()
                            assert "validated_complete" in inspect_locator(locator)
                        assert tuple(p.read_bytes() for p in tracked_paths) == tracked
                        assert tuple(p.read_bytes() for p in fresh_paths) == fresh_before
                        assert not ws.driver.generated.reservations.outstanding and not ws.driver.generated.queue.jobs
                    finally:
                        if recovery.busy:
                            wait(lambda: not recovery.busy, timeout=40)
                        assert fresh.close()
                        fresh.deleteLater()
                        drain()
    print(f"PASS {original_case}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "--inspect-abrupt":
        _inspect_abrupt(sys.argv[2], sys.argv[3])
    else:
        _run(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None)
