"""Presentation tests: verify chip styling does not change game/library data."""

from copy import deepcopy
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from game_archive_manager.library.grid_view import MasterLibraryGrid
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.grid_theme import ColorPillDelegate, archive_tone, PALETTE


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_verification_palette():
    assert archive_tone("Verified") == "verified"
    assert archive_tone("2/2 verified") == "verified"
    assert archive_tone("1/2 verified") == "pending"
    assert archive_tone("0/1 verified") == "pending"
    assert archive_tone("Not archived") == "pending"
    assert archive_tone("Failed") == "failed"
    assert PALETTE["verified"] != PALETTE["pending"]


def test_colored_delegates_installed(qapp):
    view = MasterLibraryGrid()
    assert isinstance(view.tree.itemDelegateForColumn(1), ColorPillDelegate)
    assert isinstance(view.tree.itemDelegateForColumn(2), ColorPillDelegate)
    view.close()


def test_preferred_chip_and_console_text_preserved(qapp):
    view = MasterLibraryGrid()
    view.set_library(DEMO_GAMES)
    parent = view.tree.topLevelItem(0)
    child = parent.child(0)
    console = view.tree.itemDelegateForColumn(1)
    assert console._pill(view.tree.indexFromItem(parent, 1))[0] == "PS2"
    assert console._pill(view.tree.indexFromItem(child, 1))[0] == "★ Preferred"
    assert child.text(1) == "Preferred"
    view.close()


def test_archive_chips_and_tooltips_preserved(qapp):
    view = MasterLibraryGrid()
    view.set_library(DEMO_GAMES)
    parent = view.tree.topLevelItem(0)
    child = parent.child(0)
    status = view.tree.itemDelegateForColumn(2)
    assert status._pill(view.tree.indexFromItem(parent, 2))[1] == "pending"
    assert status._pill(view.tree.indexFromItem(child, 2))[1] == "verified"
    assert "spreadsheet" in child.toolTip(2)
    view.close()


def test_search_and_data_still_unchanged(qapp):
    before = deepcopy(DEMO_GAMES)
    view = MasterLibraryGrid()
    view.set_library(DEMO_GAMES)
    view.search.setText("GameCube")
    assert not view.tree.topLevelItem(0).isHidden()
    assert view.tree.topLevelItem(1).isHidden()
    assert view.tree.topLevelItem(0).data(0, Qt.ItemDataRole.UserRole) == "demo-01"
    assert DEMO_GAMES == before
    view.close()


def test_archive_chip_width_includes_the_painted_font_dot_and_cell_margins(qapp):
    view = MasterLibraryGrid()
    try:
        view.set_library(DEMO_GAMES)
        view.resize(1050, 700)
        view.show()
        qapp.processEvents()
        index = view.tree.indexFromItem(view.tree.topLevelItem(0), 2)
        delegate = view.tree.itemDelegateForColumn(2)
        option = QStyleOptionViewItem()
        option.initFrom(view.tree)
        delegate.initStyleOption(option, index)
        font = QFont(option.font)
        font.setWeight(QFont.Weight.DemiBold)
        width = QFontMetrics(font).horizontalAdvance(index.data()) + 55
        assert delegate.sizeHint(option, index).width() >= width
        assert view.tree.columnWidth(2) >= width
    finally:
        view.close()
