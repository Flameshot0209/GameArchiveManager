from game_archive_manager.library.console_aliases import canonical_console, matches_search
from game_archive_manager.library.grid_view import MasterLibraryGrid
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.application_theme import apply_application_theme
from PySide6.QtWidgets import QApplication, QWidget, QTableWidget
from PySide6.QtGui import QPalette

def test_alias_normalization_and_no_cross_console():
    for label in ("PS2", "PlayStation 2", "sony play station-2", "ps 2"):
        assert canonical_console(label) == "PS2"
        assert matches_search(label, ["Example"], ["PS2"])
        assert not matches_search(label, ["Example"], ["PS3"])
    assert not matches_search("DS", ["Example"], ["3DS"])
    assert matches_search("adventure", ["Example Adventure"], ["PS2"])

def test_alias_same_in_grid_and_tiles():
    app = QApplication.instance() or QApplication([])
    grid = MasterLibraryGrid()
    grid.set_library(DEMO_GAMES)
    def visible():
        return ([not grid.tree.topLevelItem(i).isHidden() for i in range(grid.tree.topLevelItemCount())],
                [not grid.tiles.item(i).isHidden() for i in range(grid.tiles.count())])
    grid.search.setText("PS2")
    expected = visible()
    grid.search.setText("PlayStation 2")
    assert visible() == expected
    assert any(expected[0]) and any(expected[1])
    grid.close()

def test_shared_theme_palette():
    app = QApplication.instance() or QApplication([])
    window = QWidget()
    table = QTableWidget(window)
    apply_application_theme(window)
    assert table.palette().color(QPalette.ColorRole.Base).name() == "#1b2636"
    assert "QHeaderView::section" in window.styleSheet()
    window.close()
