"""Offscreen Windows Qt interaction acceptance on isolated fixture data."""
from dataclasses import replace
from threading import Event, get_ident
import sys
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from game_archive_manager.library.archive_review_panel import ArchiveReviewPanel
from game_archive_manager.library.archive_review_demo import create_demo_store, reopen_demo_store, open_demo_panel
from game_archive_manager.library.persistent_archive_associations import PersistentArchiveAssociations
from test_archive_manual_mapping import fixture, Provider, SCOPE, view
from test_library_front_covers import qapp


def wait(qapp, panel, seconds=15):
    deadline = time.monotonic() + seconds
    while panel.busy and time.monotonic() < deadline:
        qapp.processEvents()
        # Release the Python GIL while the Qt worker executes Python/ctypes.
        # QTest.qWait can starve that worker in a tight offscreen loop.
        time.sleep(0.01)
    assert not panel.busy, "Worker did not finish"
    qapp.processEvents()


def click(button):
    assert button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def select(panel, filename):
    for i in range(panel.files.count()):
        if filename + " |" in panel.files.item(i).text():
            panel.files.setCurrentRow(i)
            return
    raise AssertionError("Missing fixture candidate")


def decide(panel, action, target_id=None, reason="Fixture review"):
    panel.action.setCurrentIndex(panel.action.findData(action))
    if target_id is not None:
        for i in range(1, panel.target.count()):
            if panel.target.itemData(i).target_id == target_id:
                panel.target.setCurrentIndex(i)
                break
        else:
            raise AssertionError("Missing exact target")
    panel.reason.setText(reason)
    click(panel.decide_button)


@pytest.fixture
def panel(qapp, fixture):
    store, *_ = fixture
    provider = Provider(("Game.iso", "Unknown.iso", "Other.iso"))
    widget = ArchiveReviewPanel(store=store.store, namespace=store.store.scope,
        view=view(), scope=SCOPE, platform="PS2", provider=provider, development_mode=True)
    widget.show()
    qapp.processEvents()
    yield widget, provider
    if widget.busy:
        wait(qapp, widget)
    widget.close()


def scan(qapp, widget):
    widget.authorization.setChecked(True)
    click(widget.scan_button)
    wait(qapp, widget)


def test_short_window_keeps_explicit_confirmation_and_save_reachable(qapp, panel):
    widget, _ = panel
    widget.resize(1000, 430)
    qapp.processEvents()
    assert widget.height() < widget.content_scroll.widget().minimumSizeHint().height()
    assert widget.content_scroll.verticalScrollBar().maximum() > 0
    widget.content_scroll.ensureWidgetVisible(widget.save_button)
    assert widget.content_scroll.verticalScrollBar().value() > 0
    assert not widget.save_button.isEnabled() and not widget.authorization.isChecked()


def test_full_review_manual_automatic_defer_save_and_account(qapp, panel, fixture):
    widget, provider = panel
    store, vid, deluxe, _, other = fixture
    before = store.store.path.read_bytes(), store.store.library_path.read_bytes()
    assert not widget.scan_button.isEnabled() and not widget.save_button.isEnabled()
    assert not widget.scan()
    scan(qapp, widget)
    assert widget.files.count() == 3 and widget.session.pending_count == 3
    assert not widget.preview_button.isEnabled()
    select(widget, "Game.iso")
    assert "ambiguous" in widget.evidence.toPlainText()
    widget.action.setCurrentIndex(widget.action.findData("approve"))
    widget.reason.setText("Choose edition")
    assert not widget.decide_button.isEnabled()
    decide(widget, "approve", deluxe)
    select(widget, "Unknown.iso")
    assert "unmatched" in widget.evidence.toPlainText()
    decide(widget, "manual_approve", other)
    select(widget, "Other.iso")
    decide(widget, "defer")
    assert widget.session.pending_count == 0
    click(widget.preview_button)
    wait(qapp, widget)
    assert "manual_approve" in widget.summary.toPlainText()
    assert deluxe in widget.summary.toPlainText()
    assert "defer" in widget.summary.toPlainText()
    assert not widget.save_button.isEnabled()
    assert (store.store.path.read_bytes(), store.store.library_path.read_bytes()) == before
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert widget.last_result.saved.revision == 1 and widget.last_result.backup_path.is_file()
    assert "Saved review revision 1" in widget.status.text()
    assert len(store.history()) == 1 and len(store.registered_locations()) == 2
    click(widget.account_button)
    wait(qapp, widget)
    assert widget.last_accounting.observed_unique_files == 2
    assert widget.last_accounting.observed_logical_bytes == 24
    assert "not allocated disk space" in widget.summary.toPlainText()
    assert store.store.library_path.read_bytes() == before[1]


def test_changed_decision_invalidates_preview_and_confirmation(qapp, panel, fixture):
    widget, _ = panel
    scan(qapp, widget)
    for i in range(widget.files.count()):
        widget.files.setCurrentRow(i)
        decide(widget, "skip")
    click(widget.preview_button)
    wait(qapp, widget)
    widget.confirmation.setChecked(True)
    assert widget.save_button.isEnabled()
    select(widget, "Game.iso")
    decide(widget, "defer")
    assert widget.preview is None and not widget.confirmation.isChecked()
    assert not widget.save_button.isEnabled()
    click(widget.clear_button)
    assert not widget.preview_button.isEnabled()
    assert not fixture[0].history()


def test_stale_file_save_refuses_without_writes(qapp, panel, fixture):
    widget, provider = panel
    store, vid, *_ = fixture
    scan(qapp, widget)
    for i in range(widget.files.count()):
        widget.files.setCurrentRow(i)
        decide(widget, "manual_approve", vid)
    click(widget.preview_button)
    wait(qapp, widget)
    provider.size += 1
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert "evidence changed" in widget.status.text()
    assert widget.preview is None and not widget.save_button.isEnabled()
    assert not store.history()


def test_discard_requires_explicit_confirmation(qapp, panel, fixture, monkeypatch):
    widget, _ = panel
    scan(qapp, widget)
    decide(widget, "skip")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    assert not widget.reset_review() and widget.session is not None
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    click(widget.reset_button)
    assert widget.session is None and widget.files.count() == 0
    assert not fixture[0].history()


def test_worker_runs_off_ui_thread_and_prevents_close_while_busy(qapp, panel, monkeypatch):
    widget, provider = panel
    entered, release = Event(), Event()
    calls = []
    original = provider.children
    def delayed(directory):
        calls.append(get_ident())
        entered.set()
        if not release.wait(10):
            raise RuntimeError("Synthetic worker timeout")
        yield from original(directory)
    monkeypatch.setattr(provider, "children", delayed)
    widget.authorization.setChecked(True)
    click(widget.scan_button)
    try:
        assert entered.wait(3)
        assert widget.busy and not widget.scan_button.isEnabled()
        assert calls[0] != get_ident()
        assert not widget.close()
        assert not widget._closed
    finally:
        release.set()
        wait(qapp, widget)
    assert widget.session is not None


def test_incomplete_inventory_is_not_reviewable(qapp, panel, monkeypatch):
    widget, provider = panel
    def fail(directory):
        yield "Game.iso"
        raise OSError("Synthetic denied listing")
    monkeypatch.setattr(provider, "children", fail)
    scan(qapp, widget)
    assert "Incomplete inventory" in widget.status.text()
    assert "Synthetic denied listing" in widget.status.text()
    assert widget.session is None and not widget.preview_button.isEnabled()


def test_exact_store_and_scope_and_explicit_optin(qapp, fixture):
    store, *_ = fixture
    args = dict(store=store.store, namespace=store.store.scope, view=view(), scope=SCOPE,
                platform="PS2", provider=Provider())
    with pytest.raises(PermissionError):
        ArchiveReviewPanel(**args)
    with pytest.raises(ValueError):
        ArchiveReviewPanel(**{**args, "namespace": "wrong"}, development_mode=True)
    with pytest.raises(ValueError):
        ArchiveReviewPanel(**{**args, "scope": replace(SCOPE, directory="E:\\Archive")}, development_mode=True)
    assert not store.history()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows fixture only")
def test_native_demo_reopen_and_preserve_placeholder_files(qapp, tmp_path):
    store = create_demo_store(tmp_path.resolve())
    folder = store.fixture_root / "SyntheticArchives"
    original = {p.name: p.read_bytes() for p in folder.iterdir()}
    panel = open_demo_panel(store)
    panel.show()
    qapp.processEvents()
    try:
        scan(qapp, panel)
        assert panel.files.count() == 3
        select(panel, "Example Adventure.iso")
        target = panel.session.items[panel.files.currentRow()].match.suggestions[0].target
        decide(panel, "approve", target.target_id)
        select(panel, "Example Racing.iso")
        decide(panel, "defer")
        select(panel, "Unknown Fixture.iso")
        decide(panel, "skip")
        click(panel.preview_button)
        wait(qapp, panel)
        panel.confirmation.setChecked(True)
        click(panel.save_button)
        wait(qapp, panel)
        assert panel.last_result.saved.revision == 1
    finally:
        if panel.busy:
            wait(qapp, panel)
        panel.close()
    reopened = open_demo_panel(reopen_demo_store(store.path, store.store_id))
    reopened.show()
    qapp.processEvents()
    try:
        assert not reopened.authorization.isChecked()
        reopened.authorization.setChecked(True)
        click(reopened.account_button)
        wait(qapp, reopened)
        assert reopened.last_accounting.observed_unique_files == 1
        assert reopened.last_accounting.observed_logical_bytes == len(original["Example Adventure.iso"])
    finally:
        if reopened.busy:
            wait(qapp, reopened)
        reopened.close()
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == original


def register_one(qapp, widget, vid):
    scan(qapp, widget)
    for i in range(widget.files.count()):
        widget.files.setCurrentRow(i)
        if "Game.iso |" in widget.files.item(i).text():
            decide(widget, "approve", vid)
        else:
            decide(widget, "skip")
    click(widget.preview_button)
    wait(qapp, widget)
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert widget.last_result.saved.revision == 1


def inspect_one(qapp, widget):
    click(widget.inspect_button)
    wait(qapp, widget)
    assert widget.registered.count() == 2
    widget.registered.setCurrentIndex(1)
    assert "Game.iso" in widget.summary.toPlainText()
    assert "historical evidence only" in widget.summary.toPlainText()


def prepare_replacement(qapp, widget, vid):
    inspect_one(qapp, widget)
    scan(qapp, widget)
    for i in range(widget.files.count()):
        widget.files.setCurrentRow(i)
        if "Game.iso |" in widget.files.item(i).text():
            decide(widget, "manual_approve", vid)
        else:
            decide(widget, "defer")
    widget.reconcile_reason.setText("Correct edition")
    click(widget.replace_button)
    wait(qapp, widget)


def test_graphical_unregister_without_inventory_authorization(qapp, panel, fixture, monkeypatch):
    widget, _ = panel
    store, vid, *_ = fixture
    register_one(qapp, widget, vid)
    before = store.store.library_path.read_bytes()
    widget.authorization.setChecked(False)
    def forbidden(*args):
        raise AssertionError("Unregister must not refresh inventory")
    monkeypatch.setattr(widget._store, "_refresh", forbidden)
    inspect_one(qapp, widget)
    assert not widget.remove_button.isEnabled()
    widget.reconcile_reason.setText("Offline archive no longer registered")
    click(widget.remove_button)
    wait(qapp, widget)
    assert widget.preview.plan.action == "remove"
    assert "No archive access or file deletion" in widget.summary.toPlainText()
    assert len(store.history()) == 1 and not widget.save_button.isEnabled()
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert widget.last_result.saved.revision == 2
    assert widget.last_result.backup_path.is_file()
    assert len(store.history()) == 2 and not store.registered_locations()
    assert store.store.library_path.read_bytes() == before
    assert widget.registered.count() == 1 and widget.preview is None


def test_graphical_replacement_and_active_accounting(qapp, panel, fixture):
    widget, _ = panel
    store, vid, deluxe, *_ = fixture
    register_one(qapp, widget, vid)
    original = store.history()[0]
    prepare_replacement(qapp, widget, deluxe)
    assert widget.preview.plan.action == "replace"
    text = widget.summary.toPlainText()
    assert "Previous target:" in text and vid in text
    assert "New target:" in text and deluxe in text
    assert "New modification token:" in text and "no content verification" in text
    assert not widget.save_button.isEnabled()
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert widget.last_result.saved.revision == 2
    assert store.history()[0] == original
    click(widget.account_button)
    wait(qapp, widget)
    assert widget.last_accounting.observed_version_ids == (deluxe,)
    assert widget.last_accounting.observed_logical_bytes == 12


def test_reconciliation_selection_reason_and_authorization_invalidate(qapp, panel, fixture):
    widget, _ = panel
    store, vid, deluxe, *_ = fixture
    register_one(qapp, widget, vid)
    inspect_one(qapp, widget)
    widget.reconcile_reason.setText("Unregister")
    click(widget.remove_button)
    wait(qapp, widget)
    widget.confirmation.setChecked(True)
    widget.reconcile_reason.setText("Changed reason")
    assert widget.preview is None and not widget.confirmation.isChecked()
    click(widget.remove_button)
    wait(qapp, widget)
    widget.confirmation.setChecked(True)
    widget.registered.setCurrentIndex(0)
    assert widget.preview is None and not widget.save_button.isEnabled()
    prepare_replacement(qapp, widget, deluxe)
    widget.confirmation.setChecked(True)
    widget.authorization.setChecked(False)
    assert not widget.save_button.isEnabled() and not widget.confirmation.isChecked()
    widget.authorization.setChecked(True)
    assert not widget.save_button.isEnabled() and len(store.history()) == 1


def test_graphical_replacement_refuses_changed_file(qapp, panel, fixture):
    widget, provider = panel
    store, vid, deluxe, *_ = fixture
    register_one(qapp, widget, vid)
    prepare_replacement(qapp, widget, deluxe)
    provider.size += 1
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert "evidence changed" in widget.status.text()
    assert widget.preview is None and not widget.save_button.isEnabled()
    assert len(store.history()) == 1


def test_stale_registration_inspection_refused(qapp, panel, fixture):
    widget, _ = panel
    store, vid, *_ = fixture
    register_one(qapp, widget, vid)
    inspect_one(qapp, widget)
    location = store.registered_locations()[0]
    store.confirm_reconciliation(store.preview_reconciliation(location, reason="External correction"),
                                 confirmed=True)
    widget.reconcile_reason.setText("Stale selection")
    click(widget.remove_button)
    wait(qapp, widget)
    assert "not actively registered" in widget.status.text()
    assert widget.preview is None and not widget.save_button.isEnabled()
    assert len(store.history()) == 2


def test_stale_reconciliation_preview_refused(qapp, panel, fixture):
    widget, _ = panel
    store, vid, *_ = fixture
    register_one(qapp, widget, vid)
    inspect_one(qapp, widget)
    widget.reconcile_reason.setText("Unregister")
    click(widget.remove_button)
    wait(qapp, widget)
    location = store.registered_locations()[0]
    store.confirm_reconciliation(store.preview_reconciliation(location, reason="Other reviewer"),
                                 confirmed=True)
    widget.confirmation.setChecked(True)
    click(widget.save_button)
    wait(qapp, widget)
    assert "history changed" in widget.status.text()
    assert widget.preview is None and len(store.history()) == 2


def test_historical_verification_display_read_only(qapp, panel, fixture):
    from test_archive_verification_provenance import historical, DIGEST, STAMP
    widget, _ = panel
    store, vid, *_ = fixture
    register_one(qapp, widget, vid)
    historical(store, vid, matched=1)
    before = store.store.path.read_bytes(), store.store.library_path.read_bytes()
    widget.authorization.setChecked(False)
    assert not widget.provenance_button.isEnabled() and not widget.provenance()
    widget.authorization.setChecked(True)
    click(widget.provenance_button)
    wait(qapp, widget)
    report = widget.last_provenance
    assert report is not None and not report.current_content_verified
    text = widget.summary.toPlainText()
    for expected in ("Historical verification only", "historical_expected_hash_match",
                     "historical_path_size_agree_only", "record_event_agree", DIGEST, STAMP, "Event 1"):
        assert expected in text
    assert (store.store.path.read_bytes(), store.store.library_path.read_bytes()) == before


def test_verification_missing_modules_distinguished(qapp, panel, fixture):
    widget, _ = panel
    store, vid, *_ = fixture
    register_one(qapp, widget, vid)
    click(widget.provenance_button)
    wait(qapp, widget)
    assert not widget.last_provenance.records_available
    text = widget.summary.toPlainText()
    assert "Digital records available: False" in text
    assert "module_unavailable" in text and "No historical record" in text
