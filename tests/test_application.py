"""Tests for the application foundation."""

from PySide6.QtWidgets import QApplication

from game_archive_manager import __version__
from game_archive_manager.app import MainWindow
from game_archive_manager.library.view import LibraryView


def test_application_version():
    assert __version__ == "0.1.2"


def test_main_window_uses_library_module():
    app = QApplication.instance() or QApplication([])

    window = MainWindow()

    assert window.windowTitle() == "Game Archive Manager"
    assert window.findChild(LibraryView) is not None

    window.close()