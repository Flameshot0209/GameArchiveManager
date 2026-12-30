"""Synthetic tests for read-only recommendation type filtering.

The type dropdown only filters Qt rows; it never authorizes edits or creates
library data. All source libraries are temporary and synthetic.
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _library(path):
    _demo_database(path)
    return LibraryDatabase(path).create_game("Sonic Colours", "DS")


def _row(panel, other):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and set(entry.game_ids) == {"demo_sonic", other}:
            return item
    raise AssertionError("Expected synthetic pair recommendation")


def _kind(panel, kind):
    index = panel.recommendation_kind_filter.findData(kind)
    assert index >= 0, f"Kind missing from filter: {kind}"
    panel.recommendation_kind_filter.setCurrentIndex(index)


def _visible(panel):
    return [
        panel.recommendations.topLevelItem(i)
        for i in range(panel.recommendations.topLevelItemCount())
        if not panel.recommendations.topLevelItem(i).isHidden()
    ]


def _defer(panel, other):
    entry = _row(panel, other).data(0, Qt.ItemDataRole.UserRole)
    preview = panel.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Check original packaging later",
    )
    assert panel.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Check original packaging later", confirmed=True,
        expected_state=preview.state_token,
    ).changed


def test_type_options_use_actual_scan_evidence_not_hardcoded_kinds(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        selector = panel.recommendation_kind_filter
        assert selector.objectName() == "recommendationKindFilter"
        assert selector.itemText(0) == "All types"
        assert selector.itemData(0) == ""
        actual = sorted({
            panel.recommendations.topLevelItem(i).data(
                0, Qt.ItemDataRole.UserRole + 3
            )
            for i in range(panel.recommendations.topLevelItemCount())
        }, key=str.casefold)
        offered = [selector.itemData(i) for i in range(1, selector.count())]
        assert offered == actual
        assert _row(panel, other).data(
            0, Qt.ItemDataRole.UserRole + 3
        ) in offered
        assert source.read_bytes() == before
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()


def test_kind_filter_only_changes_row_visibility_and_count(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        target = _row(panel, other)
        kind = target.data(0, Qt.ItemDataRole.UserRole + 3)
        all_count = panel.recommendations.topLevelItemCount()
        _kind(panel, kind)
        visible = _visible(panel)
        assert target in visible
        assert visible
        assert all(
            row.data(0, Qt.ItemDataRole.UserRole + 3) == kind
            for row in visible
        )
        assert panel.recommendation_count.text() == (
            f"Showing {len(visible)} of {all_count} recommendations"
        )
        _kind(panel, "")
        assert len(_visible(panel)) == all_count
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_type_filter_combines_with_search_and_state_without_unlocking_edits(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        target = _row(panel, other)
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(target)
        kind = target.data(0, Qt.ItemDataRole.UserRole + 3)
        state = target.text(1)
        _kind(panel, kind)
        state_index = panel.recommendation_state_filter.findData(state)
        assert state_index >= 0
        panel.recommendation_state_filter.setCurrentIndex(state_index)
        panel.recommendation_search.setText("Sonic")
        assert target in _visible(panel)
        assert panel.compare_games_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        panel.recommendation_search.setText("this cannot match a Sonic title")
        assert target.isHidden()
        assert panel._recommendation() is None
        assert not panel.compare_games_button.isEnabled()
        assert not panel.inspect_recommendation_button.isEnabled()
        assert not panel.view_target_button.isEnabled()
        assert source.read_bytes() == original
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()


def test_changing_type_hides_selection_and_disables_all_actions(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        target = _row(panel, other)
        panel.recommendations.setCurrentItem(target)
        assert panel.compare_games_button.isEnabled()
        selector = panel.recommendation_kind_filter
        selector.addItem("Absent type", "type_not_in_this_scan")
        _kind(panel, "type_not_in_this_scan")
        assert target.isHidden()
        assert panel._recommendation() is None
        assert not panel.view_target_button.isEnabled()
        assert not panel.inspect_recommendation_button.isEnabled()
        assert not panel.compare_games_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        assert not panel.recommendation_alias.isEnabled()
        assert not panel.review_later_button.isEnabled()
        assert panel._compare_recommendation_games() is False
        assert panel._compare_games_dialog is None
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_type_filter_survives_rescan_while_kind_still_exists(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        target = _row(panel, other)
        kind = target.data(0, Qt.ItemDataRole.UserRole + 3)
        _kind(panel, kind)
        panel.recommendation_search.setText("Sonic")
        panel._rescan()
        assert panel.recommendation_kind_filter.currentData() == kind
        assert panel.recommendation_search.text() == "Sonic"
        assert all(
            item.data(0, Qt.ItemDataRole.UserRole + 3) == kind
            for item in _visible(panel)
        )
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_type_filter_falls_back_to_all_if_type_disappears(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        panel.recommendation_kind_filter.addItem(
            "Old unsupported kind", "kind_that_is_no_longer_present"
        )
        _kind(panel, "kind_that_is_no_longer_present")
        assert _visible(panel) == []
        panel._rescan()
        assert panel.recommendation_kind_filter.currentData() == ""
        assert panel.recommendation_kind_filter.findData(
            "kind_that_is_no_longer_present"
        ) == -1
        assert len(_visible(panel)) == panel.recommendations.topLevelItemCount()
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_historical_record_kind_is_visible_but_cannot_be_edited(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    try:
        _defer(editor, other)
        preview = editor.service.preview_rename(
            "demo_sonic", "Entirely Different Adventure",
            remember_old_title=False,
        )
        assert editor.service.rename_game(
            "demo_sonic", "Entirely Different Adventure",
            remember_old_title=False, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        editor.refresh()
        historical = next(
            editor.recommendations.topLevelItem(i)
            for i in range(editor.recommendations.topLevelItemCount())
            if editor.recommendations.topLevelItem(i).data(
                0, Qt.ItemDataRole.UserRole + 1
            ) is not None
        )
        kind = historical.data(0, Qt.ItemDataRole.UserRole + 3)
        assert kind
        _kind(editor, kind)
        assert historical in _visible(editor)
        editor.recommendations.setCurrentItem(historical)
        assert not editor.recommendation_rename.isEnabled()
        assert not editor.recommendation_alias.isEnabled()
        assert not editor.compare_games_button.isEnabled()
        assert not editor.keep_separate_button.isEnabled()
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_empty_recommendation_list_has_only_all_types(qapp, tmp_path):
    source = tmp_path / "one.sqlite3"
    db = LibraryDatabase(source)
    db.initialize()
    db.create_game("Unrelated Adventure", "GBA")
    before = source.read_bytes()
    backups = tmp_path / "backups"
    panel = TitleEditorPanel(source, backups, development_mode=False)
    try:
        selector = panel.recommendation_kind_filter
        assert panel.recommendations.topLevelItemCount() == 0
        assert selector.count() == 1
        assert selector.currentData() == ""
        assert panel.recommendation_count.text() == "Showing 0 of 0 recommendations"
        assert not panel.compare_games_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        assert source.read_bytes() == before
        assert not backups.exists()
    finally:
        panel.close()
