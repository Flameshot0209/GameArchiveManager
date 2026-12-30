"""The owner-facing flow is choose correct title -> confirm one safe rename.

Use only synthetic SQLite databases and disposable development copies. A
similar title on two distinct IDs is never permission to merge game versions.
"""
from __future__ import annotations

from hashlib import sha256
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.game_evidence import read_game_evidence


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _similar_pair(path):
    _demo_database(path)
    other = LibraryDatabase(path).create_game("Sonic Colours", "DS")
    return other


def _format_issue(path):
    _demo_database(path)
    # sqlite3.Connection.__exit__ commits but does not close the handle.
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute(
                "UPDATE games SET title=? WHERE id=?",
                ("Sonic  Colors", "demo_sonic")
            )


def _item(editor, kind, ids=None):
    for i in range(editor.recommendations.topLevelItemCount()):
        row = editor.recommendations.topLevelItem(i)
        rec = row.data(0, Qt.ItemDataRole.UserRole)
        if rec is not None and rec.kind == kind and (
            ids is None or set(rec.game_ids) == set(ids)
        ):
            return row
    raise AssertionError(f"Expected a {kind} recommendation")


def _choose(editor, name):
    index = editor.quick_correct_title.findData(name)
    assert index >= 0
    editor.quick_correct_title.setCurrentIndex(index)


def test_dropdown_callback_is_not_wired_before_apply_and_notice_exist(
    qapp, tmp_path, monkeypatch
):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    early = []
    reached = []
    actual = TitleEditorPanel._quick_correction_changed

    def checked(self, *args, **kwargs):
        if (not hasattr(self, "apply_correction_button")
                or not hasattr(self, "quick_correction_notice")):
            early.append(self.objectName())
            return
        reached.append(self.objectName())
        return actual(self, *args, **kwargs)

    monkeypatch.setattr(TitleEditorPanel, "_quick_correction_changed", checked)
    readonly = TitleEditorPanel(
        source, tmp_path / "readonly_backups", development_mode=False
    )
    disposable = DisposableTitleEditorPanel(source)
    sandbox = disposable.service.database_path.parent
    try:
        assert reached, "Expected correction preview after widget construction"
        assert early == [], "QComboBox emitted before correction widgets existed"
        assert readonly.quick_correct_title.count() >= 1
        assert disposable.quick_correct_title.count() >= 1
        assert source.read_bytes() == original
    finally:
        readonly.close()
        disposable.close()
    assert not sandbox.exists()
    assert not (tmp_path / "readonly_backups").exists()


def test_windows_sqlite_visual_fixture_closes_source_before_cleanup(tmp_path):
    # Keep the Python variable alive to catch the Windows distinction:
    # with sqlite3.connect(...) only commits; closing(...) releases the file.
    with TemporaryDirectory(prefix="GAM_PR32_Handle_", dir=tmp_path) as folder:
        source = Path(folder) / "single_typo.sqlite3"
        _format_issue(source)
        original = source.read_bytes()
        with closing(sqlite3.connect(source)) as connection:
            assert connection.execute(
                "SELECT title FROM games WHERE id='demo_sonic'"
            ).fetchone()[0] == "Sonic  Colors"
        assert source.read_bytes() == original
    assert not source.exists()


def test_simple_correction_is_the_primary_visible_action(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        assert panel.quick_correct_title.objectName() == "quickCorrectTitle"
        assert panel.apply_correction_button.text() == "Apply Correction"
        assert not panel.advanced_review_toggle.isChecked()
        assert panel.advanced_review_widget.isHidden()
        assert panel.apply_correction_button.isEnabled() is False
        panel.recommendations.setCurrentItem(_item(panel, "title_format"))
        _choose(panel, "Sonic Colors")
        assert "Sonic  Colors" in panel.quick_correction_notice.text()
        assert "Sonic Colors" in panel.quick_correction_notice.text()
        assert "read-only" in panel.quick_correction_notice.text().lower()
        assert not panel.apply_correction_button.isEnabled()
        assert source.read_bytes() == original
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()


def test_one_confirmed_button_click_corrects_typo_in_disposable_copy(
    qapp, tmp_path, monkeypatch
):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    panel = DisposableTitleEditorPanel(source)
    root = panel.service.database_path.parent
    captured = []
    monkeypatch.setattr(
        panel, "_confirm",
        lambda title, message: captured.append((title, message)) or True
    )
    try:
        panel.recommendations.setCurrentItem(_item(panel, "title_format"))
        _choose(panel, "Sonic Colors")
        assert panel.apply_correction_button.isEnabled()
        before_ids = {
            v.version_id for v in read_game_evidence(
                panel.service.database_path, "demo_sonic"
            ).versions
        }
        panel.apply_correction_button.click()
        after = read_game_evidence(panel.service.database_path, "demo_sonic")
        assert after.title == "Sonic Colors"
        assert {v.version_id for v in after.versions} == before_ids
        assert ("Sonic  Colors", "") in after.aliases
        assert len(captured) == 1
        assert "Confirm Title Correction" in captured[0][0]
        assert "demo_sonic" in captured[0][1]
        assert panel.recommendations.selectedItems() == []
        assert not panel.apply_correction_button.isEnabled()
        assert source.read_bytes() == original
    finally:
        panel.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_declining_confirmation_preserves_disposable_title(qapp, tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    panel = DisposableTitleEditorPanel(source)
    root = panel.service.database_path.parent
    monkeypatch.setattr(panel, "_confirm", lambda *args: False)
    try:
        panel.recommendations.setCurrentItem(_item(panel, "title_format"))
        _choose(panel, "Sonic Colors")
        assert panel._apply_title_correction() is False
        assert read_game_evidence(panel.service.database_path, "demo_sonic").title == "Sonic  Colors"
        assert source.read_bytes() == original
    finally:
        panel.close()
    assert not root.exists()


def test_two_existing_sonic_games_block_duplicate_name_and_do_not_merge(
    qapp, tmp_path, monkeypatch
):
    # A disabled correction must not spawn an invisible QMessageBox in
    # offscreen pytest; unexpected dialogs should fail immediately.
    def unexpected_warning(*args, **kwargs):
        raise AssertionError("Disabled correction opened a modal warning")
    monkeypatch.setattr(QMessageBox, "warning", unexpected_warning)
    source = tmp_path / "source.sqlite3"
    other = _similar_pair(source)
    original = sha256(source.read_bytes()).hexdigest()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    try:
        pair = _item(editor, "similar_title_review", ("demo_sonic", other))
        editor.recommendations.setCurrentItem(pair)
        _choose(editor, "Sonic Colors")
        assert not editor.apply_correction_button.isEnabled()
        assert "another logical game" in editor.quick_correction_notice.text().lower()
        assert "no change or merge" in editor.quick_correction_notice.text().lower()
        assert editor._apply_title_correction() is False
        assert read_game_evidence(editor.service.database_path, other).title == "Sonic Colours"
        assert read_game_evidence(editor.service.database_path, "demo_sonic").title == "Sonic Colors"
        assert {v.version_id for v in read_game_evidence(
            editor.service.database_path, "demo_sonic"
        ).versions} == {"sonic_ds", "sonic_wii"}
        assert sha256(source.read_bytes()).hexdigest() == original
    finally:
        editor.close()
    assert not root.exists()


def test_a_quick_correction_cannot_apply_to_a_hidden_recommendation(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.recommendations.setCurrentItem(_item(editor, "title_format"))
        _choose(editor, "Sonic Colors")
        assert editor.apply_correction_button.isEnabled()
        editor.recommendation_search.setText("no possible matching title")
        assert editor._recommendation() is None
        assert not editor.apply_correction_button.isEnabled()
        assert editor._apply_title_correction() is False
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_stale_correction_is_declined_without_reusing_old_evidence(
    qapp, tmp_path, monkeypatch
):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    panel = DisposableTitleEditorPanel(source)
    try:
        panel.recommendations.setCurrentItem(_item(panel, "title_format"))
        _choose(panel, "Sonic Colors")
        assert panel.apply_correction_button.isEnabled()
        monkeypatch.setattr(
            QMessageBox, "warning",
            lambda *args, **kw: QMessageBox.StandardButton.Ok,
        )
        plan = panel.service.preview_rename(
            "demo_sonic", "Completely Distinct Title",
            remember_old_title=False
        )
        assert panel.service.rename_game(
            "demo_sonic", "Completely Distinct Title",
            remember_old_title=False, confirmed=True,
            expected_state=plan.state_token
        ).changed
        assert panel._apply_title_correction() is False
        assert read_game_evidence(
            panel.service.database_path, "demo_sonic"
        ).title == "Completely Distinct Title"
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_unoffered_title_can_never_be_used_as_a_quick_fix(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.recommendations.setCurrentItem(_item(editor, "title_format"))
        editor.quick_correct_title.addItem("Not the proposed title", "Unrelated Game")
        _choose(editor, "Unrelated Game")
        assert not editor.apply_correction_button.isEnabled()
        assert editor._apply_title_correction() is False
        assert read_game_evidence(
            editor.service.database_path, "demo_sonic"
        ).title == "Sonic  Colors"
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_advanced_controls_are_hidden_until_requested(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _format_issue(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        assert panel.advanced_review_widget.isHidden()
        assert panel.recommendation_kind_row.isHidden()
        assert panel.recommendation_state_filter.isHidden()
        panel.advanced_review_toggle.setChecked(True)
        assert not panel.advanced_review_widget.isHidden()
        assert not panel.recommendation_kind_row.isHidden()
        assert not panel.recommendation_state_filter.isHidden()
        assert panel.view_target_button is not None
        assert panel.recommendation_alias is not None
        panel.advanced_review_toggle.setChecked(False)
        assert panel.advanced_review_widget.isHidden()
        assert panel.recommendation_kind_row.isHidden()
        assert panel.recommendation_state_filter.isHidden()
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_blocked_collision_offers_direct_readonly_comparison(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    other = _similar_pair(source)
    original = sha256(source.read_bytes()).hexdigest()
    panel = DisposableTitleEditorPanel(source)
    root = panel.service.database_path.parent
    try:
        assert panel.review_conflicting_games_button.isHidden()
        panel.recommendations.setCurrentItem(
            _item(panel, "similar_title_review", ("demo_sonic", other))
        )
        _choose(panel, "Sonic Colors")
        assert not panel.apply_correction_button.isEnabled()
        assert not panel.review_conflicting_games_button.isHidden()
        panel.review_conflicting_games_button.click()
        assert panel._compare_games_dialog is not None
        assert panel._compare_games_dialog.isVisible()
        assert all(display.isReadOnly() for display in panel._compare_games_texts)
        assert "READ-ONLY" in panel._compare_games_dialog.findChildren(
            type(panel.quick_correction_notice)
        )[0].text()
        panel._compare_games_dialog.close()
        panel.recommendation_search.setText("no such recommendation")
        assert panel.review_conflicting_games_button.isHidden()
        assert panel._compare_recommendation_games() is False
        assert sha256(source.read_bytes()).hexdigest() == original
    finally:
        panel.close()
    assert not root.exists()
    assert sha256(source.read_bytes()).hexdigest() == original


def test_readonly_collision_comparison_creates_no_backup(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    other = _similar_pair(source)
    original = source.read_bytes()
    backups = tmp_path / "readonly_backups"
    panel = TitleEditorPanel(source, backups, development_mode=False)
    try:
        panel.recommendations.setCurrentItem(
            _item(panel, "similar_title_review", ("demo_sonic", other))
        )
        _choose(panel, "Sonic Colors")
        assert not panel.apply_correction_button.isEnabled()
        assert not panel.review_conflicting_games_button.isHidden()
        panel.review_conflicting_games_button.click()
        assert panel._compare_games_dialog is not None
        assert panel._compare_games_dialog.isVisible()
        panel._compare_games_dialog.close()
        assert source.read_bytes() == original
        assert not backups.exists()
    finally:
        panel.close()
