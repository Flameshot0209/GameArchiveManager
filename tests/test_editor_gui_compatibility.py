"""Disposable full-schema editor integration and truthful save reporting."""
from contextlib import closing
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.title_reconciliation import scan_library_titles

APP = QApplication.instance() or QApplication([])


@pytest.fixture
def panel(tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.sqlite3'
    _demo_database(path)
    widget = TitleEditorPanel(path, tmp_path / 'editor_backups', development_mode=True)
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **kw: QMessageBox.StandardButton.Ok)
    yield widget
    widget.close()


def select_game(panel, game_id):
    for index in range(panel.tree.topLevelItemCount()):
        item = panel.tree.topLevelItem(index)
        if item.data(0, Qt.ItemDataRole.UserRole) == game_id:
            panel.tree.setCurrentItem(item)
            return item
    raise AssertionError('Fixture game not shown')


def add_pair(panel):
    other = LibraryDatabase(panel.service.database_path).create_game('Sonic Colours', 'DS')
    panel.refresh(selected_id='demo_sonic')
    pair = {'demo_sonic', other}
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        if set(item.data(0, Qt.ItemDataRole.UserRole).game_ids) == pair:
            panel.recommendations.setCurrentItem(item)
            return pair
    raise AssertionError('Fixture recommendation not shown')


def test_demo_uses_real_full_schema_and_source_backed_package(tmp_path):
    path = tmp_path / 'demo.sqlite3'
    _demo_database(path)
    snapshot = LibraryGridAdapter(path).load()
    assert {game['id'] for game in snapshot} == {'demo_sonic', 'demo_zelda', 'demo_persona'}
    sonic = next(game for game in snapshot if game['id'] == 'demo_sonic')
    ds = next(version for version in sonic['versions'] if version['id'] == 'sonic_ds')
    assert ds['origin'] == 'import' and ds['sha256'] is None and ds['file_path'] is None
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT COUNT(*) FROM archive_packages').fetchone() == (1,)
        assert db.execute('SELECT COUNT(*) FROM archive_package_members').fetchone() == (2,)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('PRAGMA user_version').fetchone() == (1,)
    assert scan_library_titles(path).game_count == 3


def test_demo_refuses_to_overwrite_existing_file(tmp_path):
    path = tmp_path / 'existing.sqlite3'
    path.write_bytes(b'PROTECTED EXISTING FILE')
    with pytest.raises(FileExistsError):
        _demo_database(path)
    assert path.read_bytes() == b'PROTECTED EXISTING FILE'


def test_panel_defaults_read_only_and_names_actual_destination(tmp_path, monkeypatch):
    path = tmp_path / 'disposable.sqlite3'
    _demo_database(path)
    before = path.read_bytes()
    widget = TitleEditorPanel(path, tmp_path / 'backups')
    try:
        assert 'READ ONLY' in widget.destination.text()
        assert str(path.resolve()) in widget.destination.text()
        assert not widget.rename_button.isEnabled()
        assert not widget.alias_button.isEnabled()
        assert not widget.keep_separate_button.isEnabled()
        widget.new_name.setText('No authorization')
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: pytest.fail('Read-only mode requested a write'))
        widget._rename()
        assert path.read_bytes() == before
        assert not widget.service.backup_path.exists()
    finally:
        widget.close()


def test_version_tree_retains_existing_version_ids(panel):
    parent = select_game(panel, 'demo_sonic')
    ids = {parent.child(index).data(0, Qt.ItemDataRole.UserRole + 1) for index in range(parent.childCount())}
    assert ids == {'sonic_ds', 'sonic_wii'}
    assert all(parent.child(index).data(0, Qt.ItemDataRole.UserRole) == 'demo_sonic'
               for index in range(parent.childCount()))


def test_rename_saved_despite_display_refresh_failure(panel, monkeypatch):
    select_game(panel, 'demo_sonic')
    panel.new_name.setText('A Confirmed Preferred Name')
    def failed_refresh(*a, **kw):
        raise RuntimeError('display fault after commit')
    monkeypatch.setattr(panel, 'refresh', failed_refresh)
    panel._rename()
    assert next(row[1] for row in panel.service.games() if row[0] == 'demo_sonic') == 'A Confirmed Preferred Name'
    assert 'Rename saved' in panel.status.text()
    assert 'Display refresh failed' in panel.status.text()
    assert 'No game record changed' not in panel.status.text()
    assert panel.service.match_source_title('Sonic Colors', 'DS') == 'demo_sonic'


def test_alias_saved_despite_display_refresh_failure(panel, monkeypatch):
    select_game(panel, 'demo_sonic')
    panel.alias_name.setText('Confirmed DS Alternate')
    panel.alias_platform.setCurrentText('DS')
    def failed_refresh(*a, **kw):
        raise RuntimeError('display fault after commit')
    monkeypatch.setattr(panel, 'refresh', failed_refresh)
    panel._add_alias()
    assert panel.service.match_source_title('Confirmed DS Alternate', 'DS') == 'demo_sonic'
    assert panel.service.match_source_title('Confirmed DS Alternate', 'Wii') is None
    assert 'Alias saved' in panel.status.text()
    assert 'Display refresh failed' in panel.status.text()
    assert 'not saved' not in panel.status.text()


def test_disambiguating_rename_can_decline_old_alias(panel):
    LibraryDatabase(panel.service.database_path).create_game('Sonic Colors', 'PS3')
    panel.refresh(selected_id='demo_sonic')
    panel.remember_old_title.setChecked(False)
    panel.new_name.setText('Sonic Colors Curated')
    panel._rename()
    assert next(row[1] for row in panel.service.games() if row[0] == 'demo_sonic') == 'Sonic Colors Curated'
    assert panel.service.aliases('demo_sonic') == ()
    assert len(panel.service.games()) == 4


def test_confirmation_stale_title_blocks_rename(panel, monkeypatch):
    select_game(panel, 'demo_sonic')
    def concurrent_edit(*args, **kwargs):
        with closing(sqlite3.connect(panel.service.database_path)) as db:
            db.execute('UPDATE games SET title=? WHERE id=?', ('External Confirmed Name', 'demo_sonic'))
            db.commit()
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, 'question', concurrent_edit)
    panel.new_name.setText('Stale Proposal')
    panel._rename()
    assert next(row[1] for row in panel.service.games() if row[0] == 'demo_sonic') == 'External Confirmed Name'
    assert not panel.service.backup_path.exists()
    assert 'declined' in panel.status.text()


def test_recommended_rename_is_only_preparation(panel):
    add_pair(panel)
    before = panel.service.database_path.read_bytes()
    panel._prepare_recommended_edit(False)
    assert panel.tabs.currentIndex() == 0
    assert panel.service.database_path.read_bytes() == before
    assert not panel.service.backup_path.exists()
    assert 'No change has been made' in panel.status.text()


def test_keep_separate_persists_and_removes_only_pair(panel):
    pair = add_pair(panel)
    panel.decision_reason.setText('Owner confirmed separate games')
    panel._keep_separate()
    assert tuple(sorted(pair)) in panel.service.separate_pairs()
    report = scan_library_titles(panel.service.database_path)
    assert not any(set(item.game_ids) == pair for item in report.recommendations)
    reopened = TitleEditorPanel(panel.service.database_path, panel.service.backup_directory)
    try:
        assert tuple(sorted(pair)) in reopened.service.separate_pairs()
    finally:
        reopened.close()


def test_review_later_persists_and_stays_visible(panel):
    pair = add_pair(panel)
    panel.decision_reason.setText('Need to check this spelling later')
    panel._review_later()
    report = scan_library_titles(panel.service.database_path)
    deferred = next(item for item in report.deferred if set(item.game_ids) == pair)
    assert deferred.deferred_reason == 'Need to check this spelling later'
    assert deferred.deferred_at
    reopened = TitleEditorPanel(panel.service.database_path, panel.service.backup_directory)
    try:
        states = [reopened.recommendations.topLevelItem(i).text(1)
                  for i in range(reopened.recommendations.topLevelItemCount())]
        assert 'Review Later' in states
    finally:
        reopened.close()


def test_cancel_keep_separate_does_not_create_metadata_or_backup(panel, monkeypatch):
    add_pair(panel)
    before = panel.service.database_path.read_bytes()
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.No)
    panel._keep_separate()
    assert panel.service.database_path.read_bytes() == before
    assert panel.service.separate_pairs() == ()
    assert not panel.service.backup_path.exists()


@pytest.mark.parametrize('action', ['rename', 'alias', 'separate', 'later'])
def test_changed_recommendation_evidence_requires_rescan(panel, action, monkeypatch):
    add_pair(panel)
    with closing(sqlite3.connect(panel.service.database_path)) as db:
        db.execute('UPDATE games SET title=? WHERE id=?', ('Clearly Different Game', 'demo_sonic'))
        db.commit()
    before = panel.service.database_path.read_bytes()
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: pytest.fail('Stale evidence reached confirmation'))
    if action == 'rename':
        panel._prepare_recommended_edit(False)
    elif action == 'alias':
        panel._prepare_recommended_edit(True)
    elif action == 'separate':
        panel._keep_separate()
    else:
        panel._review_later()
    assert panel.service.database_path.read_bytes() == before
    assert panel.service.separate_pairs() == ()
    assert panel.service.deferred() == ()
    assert not panel.service.backup_path.exists()
    assert 'refresh and review' in panel.status.text()


@pytest.mark.parametrize('action', ['separate', 'later'])
def test_change_after_fresh_scan_cannot_receive_new_authorizing_token(panel, monkeypatch, action):
    """An old scan returned after a write must not be blessed by a new preview."""
    import game_archive_manager.library.editor_view as view
    add_pair(panel)
    real_scan = view.scan_library_titles
    changed = {}

    def scan_then_concurrent_change(path, **kwargs):
        report = real_scan(path, **kwargs)
        with closing(sqlite3.connect(path)) as db:
            db.execute('UPDATE games SET title=? WHERE id=?', ('Concurrent Unrelated Title', 'demo_sonic'))
            db.commit()
        changed['bytes'] = panel.service.database_path.read_bytes()
        return report

    monkeypatch.setattr(view, 'scan_library_titles', scan_then_concurrent_change)
    if action == 'separate':
        panel._keep_separate()
    else:
        panel._review_later()
    assert changed
    assert panel.service.database_path.read_bytes() == changed['bytes']
    assert panel.service.separate_pairs() == ()
    assert panel.service.deferred() == ()
    assert not panel.service.backup_path.exists()
    assert 'declined' in panel.status.text()


def test_obsolete_review_later_evidence_is_readable_after_restart_without_edit_actions(panel, monkeypatch):
    add_pair(panel)
    panel.decision_reason.setText('Original spelling needs checking')
    panel._review_later()
    saved = panel.service.deferred()[0]
    with closing(sqlite3.connect(panel.service.database_path)) as db:
        db.execute('UPDATE games SET title=? WHERE id=?', ('Changed Curated Title', 'demo_sonic'))
        db.commit()
    reopened = TitleEditorPanel(panel.service.database_path, panel.service.backup_directory,
                                development_mode=True)
    try:
        history = next(reopened.recommendations.topLevelItem(index)
                       for index in range(reopened.recommendations.topLevelItemCount())
                       if reopened.recommendations.topLevelItem(index).data(
                           0, Qt.ItemDataRole.UserRole + 1) is not None)
        reopened.recommendations.setCurrentItem(history)
        text = reopened.recommendation_details.text()
        assert 'Sonic Colors' in text and 'Sonic Colours' in text
        assert 'sonic_ds' in text and 'demo_sonic' in text
        assert saved.evidence_signature in text
        assert saved.created_at in text and 'Original spelling needs checking' in text
        assert 'historical evidence' in text
        assert not reopened.recommendation_rename.isEnabled()
        assert not reopened.recommendation_alias.isEnabled()
        assert not reopened.keep_separate_button.isEnabled()
        assert not reopened.review_later_button.isEnabled()
        before = panel.service.database_path.read_bytes()
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: pytest.fail('Historical evidence requested a write'))
        reopened._prepare_recommended_edit(False)
        reopened._keep_separate()
        reopened._review_later()
        assert panel.service.database_path.read_bytes() == before
    finally:
        reopened.close()
