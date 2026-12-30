"""Windows/PySide6 acceptance tests for the standalone title editor."""
import sqlite3
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_demo import _demo_database

APP = QApplication.instance() or QApplication([])


def panel(tmp_path):
    db=tmp_path/'sample.sqlite3'
    _demo_database(db)
    return TitleEditorPanel(db,tmp_path/'backups', development_mode=True)


def test_ui_is_resizable_with_splitter(tmp_path):
    p=panel(tmp_path)
    try:
        assert p.width()>=1000
        assert p.splitter.count()==2
        assert p.tree.topLevelItemCount()==3
    finally:p.close()


def test_short_editor_window_keeps_confirmation_controls_scrollable(tmp_path):
    p = panel(tmp_path)
    try:
        p.resize(1000, 430)
        p.show()
        QApplication.processEvents()
        assert p.height() < p.content_scroll.widget().minimumSizeHint().height()
        assert p.content_scroll.verticalScrollBar().maximum() > 0
        p.content_scroll.ensureWidgetVisible(p.alias_button)
        assert p.content_scroll.verticalScrollBar().value() > 0
        assert p.content_scroll.widget().isAncestorOf(p.alias_button)
    finally:
        p.close()


def test_editor_action_labels_are_confirm_only_in_both_modes(tmp_path):
    editable = panel(tmp_path)
    readonly = None
    try:
        readonly = TitleEditorPanel(
            editable.service.database_path,
            tmp_path / 'readonly-backups',
            development_mode=False,
        )
        for viewer in (editable, readonly):
            assert viewer.rename_button.text() == 'Confirm Rename'
            assert viewer.alias_button.text() == 'Confirm Alias'
        # The button wording must not unlock writes in read-only mode.
        assert not readonly.rename_button.isEnabled()
        assert not readonly.alias_button.isEnabled()
        assert not (tmp_path / 'readonly-backups').exists()
    finally:
        if readonly is not None:
            readonly.close()
        editable.close()


def test_tree_expands_console_versions(tmp_path):
    p=panel(tmp_path)
    try:
        sonic=next(p.tree.topLevelItem(i) for i in range(p.tree.topLevelItemCount())
                   if p.tree.topLevelItem(i).data(0,Qt.ItemDataRole.UserRole)=='demo_sonic')
        assert sonic.childCount()==2
    finally:p.close()


def test_rename_confirmed_updates_ui_and_database(tmp_path,monkeypatch):
    p=panel(tmp_path)
    try:
        monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.Yes)
        gid=p._game_id()
        old=next(item[1] for item in p.service.games() if item[0]==gid)
        p.new_name.setText('Demo Renamed')
        p._rename()
        assert next(item[1] for item in p.service.games() if item[0]==gid)=='Demo Renamed'
        assert p.service.match_source_title(old)==gid
        assert p.service.backup_path.is_file()
    finally:p.close()


def test_cancel_rename_no_write(tmp_path,monkeypatch):
    p=panel(tmp_path)
    try:
        monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.No)
        before=p.service.games()
        p.new_name.setText('Should Not Change')
        p._rename()
        assert p.service.games()==before
        assert not p.service.backup_path.exists()
    finally:p.close()


def test_add_alias_confirmed(tmp_path,monkeypatch):
    p=panel(tmp_path)
    try:
        monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.Yes)
        gid=p._game_id()
        p.alias_name.setText('Different Store Title')
        p.alias_platform.setCurrentText('DS')
        p._add_alias()
        assert p.service.match_source_title('Different Store Title','DS')==gid
    finally:p.close()


def test_no_game_selected_disables_actions(tmp_path):
    p=panel(tmp_path)
    try:
        p.tree.clearSelection()
        p._selection_changed()
        assert not p.rename_button.isEnabled()
        assert not p.alias_button.isEnabled()
    finally:p.close()


def test_ui_has_no_delete_or_merge_actions(tmp_path):
    p=panel(tmp_path)
    try:
        text=' '.join(button.text() for button in p.findChildren(QPushButton))
        assert 'Delete Game' not in text
        assert 'Merge Games' not in text
    finally:p.close()


def test_default_demo_data_contains_imported_verified_without_fake_hash(tmp_path):
    p=panel(tmp_path)
    try:
        with sqlite3.connect(p.service.database_path) as db:
            assert db.execute('SELECT origin FROM digital_records WHERE version_id=?',('sonic_ds',)).fetchone()==('imported',)
    finally:p.close()
