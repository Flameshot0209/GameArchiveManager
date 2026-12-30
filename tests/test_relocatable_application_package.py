"""Offline synthetic package and application startup qualification."""
import json
from pathlib import Path
import shutil

import pytest

from game_archive_manager.application_startup import open_session, main
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.portable_bootstrap import inventory, verify_payload
from game_archive_manager.core.portable_distribution import create_portable_distribution
from game_archive_manager.library.application_profiles import read_application_profile


def test_portable_package_manifest_survives_copy_and_refuses_damage(tmp_path):
    site, interpreter = tmp_path / "site", tmp_path / "interpreter"
    site.mkdir()
    interpreter.mkdir()
    (site / "fake-package").mkdir()
    (site / "fake-package" / "__init__.py").write_text("# synthetic only", encoding="utf8")
    from test_package_maintenance import version_fixture
    version_fixture(site, "1.0.0")
    (interpreter / "python.exe").write_bytes(b"not an executable - fixture only")
    expected = {"site": inventory(site), "python": inventory(interpreter)}
    original = tmp_path / "portable original"
    receipt = create_portable_distribution(original, site, interpreter, "a"*40, expected,
                                           development_mode=True, confirmed=True)
    copied = tmp_path / "different device simulation"
    shutil.copytree(original, copied)
    executable, app_site = verify_payload(copied, receipt["manifest_sha256"])
    assert executable == copied / "app" / "python" / "python.exe"
    assert app_site == copied / "app" / "site"
    assert not (copied / "GAM-data").exists()
    command = (copied / "Launch-GAM.cmd").read_text()
    assert "%~dp0app\\python\\python.exe" in command
    assert str(original) not in command and str(site) not in command
    (app_site / "fake-package" / "__init__.py").write_text("# changed", encoding="utf8")
    with pytest.raises(ValueError, match="sealed"):
        verify_payload(copied, receipt["manifest_sha256"])
    verify_payload(original, receipt["manifest_sha256"])


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_fresh_offline_application_workspace_smoke(tmp_path, mode):
    parent = tmp_path / mode
    parent.mkdir()
    arg = "--portable-root" if mode == "portable" else "--standard-data"
    assert main([arg, str(parent), "--qualification", "--smoke"]) == 0
    layout = (ApplicationLayout.portable(parent) if mode == "portable"
              else ApplicationLayout.standard(parent))
    assert layout.library_database().is_file()
    with open_session(layout) as session:
        assert session.destination is None
        assert session.pipeline.jobs() == ()
        assert session.prepare("PS2") == ()
        with pytest.raises(ValueError, match="No authorized"):
            session.start()


def test_relative_source_profile_relocates_without_accounts(tmp_path):
    root = tmp_path / "original"
    root.mkdir()
    (root / "Games").mkdir()
    layout = ApplicationLayout.portable(root, create=True)
    data = {
        "format": 1, "destination": {"relative": "Games"},
        "release_rules": [{"host": "fixture.invalid", "path_prefix": "/approved/",
                           "permission_reference": "synthetic test scope"}],
        "releases": [],
        "artwork": {"enabled": ["LaunchBox"], "rules": [], "gametdb_index": None,
                    "launchbox_index": "does-not-exist.json", "launchbox_access_verified": False},
        "limits": {"download_bytes": 4096, "extracted_bytes": 4096},
    }
    file = layout.root / "acquisition-profile.json"
    file.write_text(json.dumps(data), encoding="utf8")
    profile = read_application_profile(layout)
    assert profile["destination"] == root / "Games"
    assert not profile["artwork_resolver"].providers
    moved = tmp_path / "new-location"
    shutil.copytree(root, moved)
    assert read_application_profile(ApplicationLayout.portable(moved))["destination"] == moved / "Games"
    data["destination"] = {"relative": "../not-owned"}
    file.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError):
        read_application_profile(layout)


def test_application_title_and_export_use_live_owned_library(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox, QFileDialog
    from game_archive_manager.app import MainWindow
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library.database import LibraryDatabase
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "app"
    root.mkdir()
    layout = ApplicationLayout.portable(root, create=True)
    database = initialize_library(layout)
    db = LibraryDatabase(database)
    db.create_game("Before Rename", "PS2")
    session = open_session(layout)
    window = MainWindow(application_acquisition_session=session)
    panel = window.application_library_view.connected_panel
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    def fail(*args, **kwargs):
        pytest.fail(str(args[1:]))
    monkeypatch.setattr(QMessageBox, "warning", fail)
    try:
        assert panel.open_title_review()
        editor = panel._title_review_window
        editor.tree.setCurrentItem(editor.tree.topLevelItem(0))
        editor.new_name.setText("After Rename")
        assert editor.rename_button.isEnabled()
        editor.rename_button.click()
        assert db.list_games()[0]["title"] == "After Rename"
        assert "After Rename" in panel.grid.tree.topLevelItem(0).text(0)
        assert editor._application_storage.published is not None
        output = tmp_path / "export.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            lambda *a, **k: (str(output), "CSV (*.csv)"))
        assert panel.open_application_export()
        original = output.read_bytes()
        assert b"After Rename" in original
        assert not panel.open_application_export()
        assert output.read_bytes() == original
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_application_import_live_pending_and_reopen(tmp_path, monkeypatch, mode):
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QFileDialog
    from game_archive_manager.app import MainWindow
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library.database import LibraryDatabase
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "app"
    root.mkdir()
    layout = (ApplicationLayout.portable(root, create=True) if mode == "portable"
              else ApplicationLayout.standard(root, create=True))
    database = initialize_library(layout)
    LibraryDatabase(database).create_game("Already Present", "PS2")
    source = tmp_path / "test.csv"
    source.write_text("Game Title,Preferred Platform,Downloaded / Archived\nNew Puzzle,DS,No\nNew Racer,PSP,Yes\n",
                      encoding="utf-8")
    original = source.read_bytes()
    session = open_session(layout)
    window = MainWindow(application_acquisition_session=session)
    panel = window.application_library_view.connected_panel
    monkeypatch.setattr(QDialog, "exec", lambda *a: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    def fail(*args, **kwargs):
        pytest.fail(str(args[1:]))
    monkeypatch.setattr(QMessageBox, "critical", fail)
    monkeypatch.setattr(QMessageBox, "warning", fail)
    try:
        assert panel.open_title_review()
        assert panel.open_pending_acquisition()
        assert panel.open_spreadsheet_import()
        dialog = panel._import_dialog
        assert panel.import_button.isEnabled()
        assert panel.open_spreadsheet_import() and panel._import_dialog is dialog
        dialog.review.load_file(source)
        assert dialog.review.draft.summary().create == 2
        assert dialog.review.execute_import()
        assert panel.grid.tree.topLevelItemCount() == 3
        assert panel._title_review_window.tree.topLevelItemCount() == 3
        assert len(session.prepare("DS")) == 1
        assert len(session.prepare("PSP")) == 0
        assert source.read_bytes() == original
        assert (dialog.backup_directory / "master_library.pre_import.sqlite3").is_file()
        output = tmp_path / "export.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(output), "CSV (*.csv)"))
        assert panel.open_application_export()
        assert b"New Puzzle" in output.read_bytes()
        panel.workspace_tabs.close_page(dialog)
        assert panel._import_dialog is None
        assert panel.open_spreadsheet_import()
        assert panel._import_dialog is not dialog
        assert panel._import_dialog.review.draft is None
    finally:
        window.close()
        app.processEvents()
    with open_session(layout) as reopened:
        assert len(reopened.prepare("DS")) == 1

def test_application_profile_setup_portable_relative_and_offline_recovery(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QDialog
    from game_archive_manager.library.application_profile_dialog import ApplicationProfileDialog
    from game_archive_manager.library.application_profiles import profile_document
    from game_archive_manager.library.database import LibraryDatabase
    app = QApplication.instance() or QApplication([])
    root=tmp_path / "portable"
    root.mkdir()
    destination=root / "Games"
    destination.mkdir()
    layout=ApplicationLayout.portable(root, create=True)
    catalog=tmp_path / "catalog.json"
    catalog.write_text(json.dumps({
        "release_rules":[dict(host="fixture.invalid",path_prefix="/approved/",
                              permission_reference="Synthetic catalog permission")],
        "releases":[dict(title="Future Puzzle",platform="PS2",edition="",
                         url="https://fixture.invalid/approved/example.zip",expected_zip_sha256="")]
    }),encoding="utf-8")
    original=catalog.read_bytes()
    def fail(*args, **kwargs):
        pytest.fail(str(args[1:]))
    monkeypatch.setattr(QMessageBox,"warning",fail)
    monkeypatch.setattr(QFileDialog,"getExistingDirectory",lambda *a, **k: str(destination))
    monkeypatch.setattr(QFileDialog,"getOpenFileName",lambda *a, **k: (str(catalog),"JSON (*.json)"))
    with open_session(layout) as session:
        dialog=ApplicationProfileDialog(session)
        dialog._choose_destination()
        dialog._load_catalog()
        dialog.artwork.setChecked(True)
        dialog._save()
        assert dialog.result()==QDialog.DialogCode.Accepted
        assert session.profile_restart_required
        with pytest.raises(ValueError,match="Restart"):
            session.start()
        data,digest=profile_document(layout)
        assert data["destination"]=={"relative":"Games"}
        assert data["artwork"]["enabled"]==["Libretro","GameTDB"]
        assert catalog.read_bytes()==original
    with open_session(layout) as session:
        assert session.destination==destination
        assert not session.profile_restart_required
        assert len(session.artwork.resolver.providers)==2
        db=LibraryDatabase(layout.library_database())
        gid=db.create_game("Future Puzzle","PS2")
        assert session.prepare("PS2")[0][1].version_id==db.list_versions(gid)[0]["id"]
    moved=tmp_path / "relocated"
    shutil.copytree(root,moved)
    new_layout=ApplicationLayout.portable(moved)
    with open_session(new_layout) as session:
        assert session.destination==moved/"Games"
    (moved/"Games").rename(moved/"Unavailable Games")
    with open_session(new_layout) as session:
        assert session.destination is None
        assert session.profile_issue
        assert len(session.adapter.load())==1
        assert session.prepare("PS2")[0][1] is None
        assert profile_document(new_layout)[1]==digest

def test_verification_progress_preserves_exact_seal(tmp_path):
    site, python = tmp_path / "site", tmp_path / "python"
    site.mkdir()
    python.mkdir()
    (site / "fixture.py").write_bytes(b"first")
    from test_package_maintenance import version_fixture
    version_fixture(site, "1.0.0")
    (python / "python.exe").write_bytes(b"second")
    expected = {"site": inventory(site), "python": inventory(python)}
    target = tmp_path / "portable"
    receipt = create_portable_distribution(target, site, python, "a"*40, expected,
                                           development_mode=True, confirmed=True)
    progress = []
    verify_payload(target, receipt["manifest_sha256"], progress=lambda *event: progress.append(event))
    assert progress[0] == ("site", 0, expected["site"]["entries"], 0, expected["site"]["bytes"])
    assert progress[-1] == ("python", 1, 1, 6, 6)
    (target / "app" / "site" / "fixture.py").write_bytes(b"other")
    with pytest.raises(ValueError, match="sealed"):
        verify_payload(target, receipt["manifest_sha256"], progress=lambda *event: None)

def test_package_maintenance_lock_exclusive_releases_and_rejects_foreign_contents(tmp_path):
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    import pytest
    with package_use_lock(tmp_path):
        with pytest.raises(RuntimeError, match="already running"):
            with package_use_lock(tmp_path):
                pytest.fail("a second session acquired the package")
    with package_use_lock(tmp_path):
        pass
    lock = tmp_path / "GAM-use.lock"
    lock.write_bytes(b"unfamiliar file")
    with pytest.raises(ValueError, match="Unexpected"):
        with package_use_lock(tmp_path):
            pytest.fail("foreign contents accepted")
    assert lock.read_bytes() == b"unfamiliar file"
