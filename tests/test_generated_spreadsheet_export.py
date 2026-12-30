"""Generated Standard/Portable exports, no hard-link dependence on Windows."""
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library import generated_spreadsheet_export as module
from game_archive_manager.library.import_mapping import prepare_import
from test_generated_import_execution import setup
from test_spreadsheet_export import csv_rows, excel_rows

OPT = dict(development_mode=True, confirmed=True)


@pytest.mark.parametrize("mode", ["standard", "portable"])
@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_scoped_export_and_independent_receipt(tmp_path, mode, kind, monkeypatch):
    p, review = setup(tmp_path, mode)
    source = p.path.read_bytes()
    if os.name == "nt":
        def no_links(*args):
            raise OSError("simulated filesystem without hard links")
        monkeypatch.setattr(os, "link", no_links)
    first, anchor = module.export_generated_library(p, kind, **OPT)
    path = Path(first.file_path)
    assert path.parent.parent == p.run.directory and path.name == "library." + kind
    assert first.logical_games == 2 and first.console_versions == 3
    rows = csv_rows(path) if kind == "csv" else excel_rows(path, "Console Versions")
    assert len(rows) == 3 and {r["Game Title"] for r in rows} == {"Generated Adventure", "Generated Racing"}
    assert len(prepare_import(path, **({'sheet_name': 'Console Versions', 'header_row': 1} if kind == 'xlsx' else {})).rows) == 3
    if kind == "xlsx":
        assert len(excel_rows(path, "Master Library")) == 2
    run = RuntimeFixtureRun.reopen(p.run.receipt(), development_mode=True)
    assert module.verify_generated_export(run.runtime, anchor)["result"]["file_path"] == str(path)
    old = path.read_bytes(), anchor.read_bytes()
    second, second_anchor = module.export_generated_library(p, kind, **OPT)
    assert second.file_path != first.file_path and second_anchor != anchor
    assert (path.read_bytes(), anchor.read_bytes()) == old
    assert p.path.read_bytes() == source
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("case", ["no_confirmation", "source_changed", "unknown_source_file",
                                  "collision", "publish_failure", "receipt_changed", "output_changed",
                                  "foreign_runtime", "replaced_output"])
def test_generated_export_refusal(tmp_path, case, monkeypatch):
    p, review = setup(tmp_path, "portable")
    before = p.path.read_bytes()
    if case == "no_confirmation":
        with pytest.raises(PermissionError):
            module.export_generated_library(p, "csv", development_mode=True)
        assert not list(p.run.directory.glob("gam-library-export-*"))
    elif case == "source_changed":
        p.path.write_bytes(before + b"edited")
        with pytest.raises(ValueError):
            module.export_generated_library(p, "csv", **OPT)
        assert p.path.read_bytes() == before + b"edited"
        assert not list(p.run.directory.glob("gam-library-export-*"))
        return
    elif case == "unknown_source_file":
        extra = p.path.with_suffix(".extra")
        extra.write_bytes(b"keep")
        with pytest.raises(ValueError):
            module.export_generated_library(p, "csv", **OPT)
        assert extra.read_bytes() == b"keep"
    elif case in ("collision", "publish_failure"):
        name = "rename" if os.name == "nt" else "link"
        original = getattr(os, name)
        def interrupted(stage, target):
            if case == "collision":
                target.write_bytes(b"foreign spreadsheet")
                return original(stage, target)
            raise OSError("simulated media error")
        monkeypatch.setattr(os, name, interrupted)
        with pytest.raises(RuntimeError, match="evidence retained"):
            module.export_generated_library(p, "csv", **OPT)
        owned, = list(p.run.directory.glob("gam-library-export-*"))
        assert (owned / "spreadsheet.pending").is_file()
        if case == "collision":
            assert (owned / "library.csv").read_bytes() == b"foreign spreadsheet"
        else:
            assert not (owned / "library.csv").exists()
        assert not list(p.run.runtime.checked_path("logs").glob("gam-library-export-*.json"))
    else:
        result, anchor = module.export_generated_library(p, "csv", **OPT)
        output = Path(result.file_path)
        runtime = p.run.runtime
        if case == "receipt_changed":
            anchor.write_bytes(anchor.read_bytes() + b" ")
        elif case == "output_changed":
            output.write_bytes(output.read_bytes() + b"changed")
        elif case == "replaced_output":
            raw = output.read_bytes()
            output.rename(output.with_name("previous.csv"))
            output.write_bytes(raw)
        else:
            other = tmp_path / "other"
            other.mkdir()
            other_placement, _ = setup(other, "standard")
            runtime = other_placement.run.runtime
        with pytest.raises((ValueError, OSError)):
            module.verify_generated_export(runtime, anchor)
    assert p.path.read_bytes() == before


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_actual_generated_main_window_export(tmp_path, mode):
    code = r"""
from pathlib import Path
import sys
from unittest.mock import patch
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox
from game_archive_manager.app import MainWindow
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.library.generated_spreadsheet_export import verify_generated_export
base = Path(sys.argv[1])
runtime = RuntimeRoot.create(base / 'runtime', RuntimeConfig(sys.argv[2], 'conservative'),
                             development_mode=True, confirmed=True)
run = RuntimeFixtureRun.create(runtime, development_mode=True, confirmed=True)
app = QApplication([])
window = MainWindow(generated_library_runtime_run=run)
panel = window.generated_library_view.connected_panel
window.show()
assert not panel.generated_export_button.isEnabled() and not panel.open_generated_export()
assert panel.create_development_library()
assert panel.generated_export_button.isEnabled()
before = panel.library_path.read_bytes()
with patch.object(QInputDialog, 'getItem', return_value=('CSV (.csv)', True)), patch.object(
    QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
    assert not panel.open_generated_export()
assert not list(run.directory.glob('gam-library-export-*'))
for kind in ('CSV (.csv)', 'Excel workbook (.xlsx)'):
    with patch.object(QInputDialog, 'getItem', return_value=(kind, True)), patch.object(
        QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), patch.object(
        QMessageBox, 'information') as info:
        assert panel.open_generated_export()
        assert info.call_count == 1
anchors = list(runtime.checked_path('logs').glob('gam-library-export-*.json'))
assert len(anchors) == 2
assert {verify_generated_export(runtime, a)['result']['file_type'] for a in anchors} == {'csv', 'xlsx'}
assert panel.library_path.read_bytes() == before
window.close()
print('GUI_EXPORT_OK', flush=True)
"""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), mode],
                          env=env, capture_output=True, text=True, timeout=100)
    assert proc.returncode == 0 and "GUI_EXPORT_OK" in proc.stdout, proc.stdout + proc.stderr


@pytest.mark.parametrize("phase", ["staged", "published", "receipt"])
def test_abrupt_export_exit_preserves_original_and_requires_complete_receipt(tmp_path, phase):
    code = r"""
from pathlib import Path
import os, sys, json
from test_generated_import_execution import setup
from game_archive_manager.library import generated_spreadsheet_export as module
base = Path(sys.argv[1])
p, review = setup(base, 'portable')
(base / 'run.json').write_text(p.run.receipt())
(base / 'original.json').write_text(json.dumps({'path':str(p.path),
    'sha':__import__('hashlib').sha256(p.path.read_bytes()).hexdigest()}))
phase = sys.argv[2]
publish = module._publish
if phase in ('staged', 'published'):
    def interrupted(*args):
        if phase == 'published':
            publish(*args)
        os._exit(91)
    module._publish = interrupted
else:
    # The completion receipt has been flushed, but caller did not get its acknowledgement.
    module.verify_generated_export = lambda *a: os._exit(91)
module.export_generated_library(p, 'xlsx', confirmed=True, development_mode=True)
"""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), phase],
                          env=env, capture_output=True, text=True, timeout=100)
    assert proc.returncode == 91, proc.stdout + proc.stderr
    run = RuntimeFixtureRun.reopen((tmp_path / "run.json").read_text(), development_mode=True)
    original = json.loads((tmp_path / "original.json").read_text())
    from hashlib import sha256
    assert sha256(Path(original["path"]).read_bytes()).hexdigest() == original["sha"]
    owned, = run.directory.glob("gam-library-export-*")
    anchors = list(run.runtime.checked_path("logs").glob("gam-library-export-*.json"))
    if phase == "staged":
        assert (owned / "spreadsheet.pending").is_file()
        assert not (owned / "library.xlsx").exists() and not anchors
    elif phase == "published":
        assert (owned / "library.xlsx").is_file()
        assert not anchors
    else:
        anchor, = anchors
        value = module.verify_generated_export(run.runtime, anchor)
        assert value["result"]["file_type"] == "xlsx"
        assert value["sha256"] == sha256((owned / "library.xlsx").read_bytes()).hexdigest()


def test_source_change_after_publication_has_no_completion_receipt(tmp_path, monkeypatch):
    p, review = setup(tmp_path, "standard")
    before = p.path.read_bytes()
    original = module._publish
    def changed(*args):
        output = original(*args)
        p.path.write_bytes(before + b"simulated external change")
        return output
    monkeypatch.setattr(module, "_publish", changed)
    with pytest.raises(RuntimeError, match="evidence retained"):
        module.export_generated_library(p, "csv", **OPT)
    assert not list(p.run.runtime.checked_path("logs").glob("gam-library-export-*.json"))
    retained, = p.run.directory.glob("gam-library-export-*")
    assert (retained / "library.csv").is_file()
    assert p.path.read_bytes() == before + b"simulated external change"
