import pytest
from game_archive_manager.application_startup import initialize_library, open_session
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.portable_bootstrap import package_use_lock
from game_archive_manager.core.standard_data_removal import remove_standard_data
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage


def data(tmp_path):
    parent = tmp_path / "application"
    parent.mkdir()
    layout = ApplicationLayout.standard(parent, create=True)
    initialize_library(layout)
    with open_session(layout):
        pass
    ApplicationTitleStorage(layout).create_session_baseline()
    archive = tmp_path / "actual-games"
    archive.mkdir()
    (archive / "game.iso").write_bytes(b"irreplaceable")
    return parent, layout, archive


def test_independently_confirmed_standard_data_removal_preserves_collection(tmp_path):
    parent, layout, archive = data(tmp_path)
    with pytest.raises(PermissionError):
        remove_standard_data(parent, confirmed=True)
    with package_use_lock(parent, state=True):
        with pytest.raises(RuntimeError, match="already running"):
            remove_standard_data(parent, confirmed=True, confirm_data_loss=True)
    remove_standard_data(parent, confirmed=True, confirm_data_loss=True)
    assert not layout.root.exists()
    assert (archive / "game.iso").read_bytes() == b"irreplaceable"
    assert ApplicationLayout.standard(parent, create=True).layout_id != layout.layout_id


@pytest.mark.parametrize("relative", ["staging/game.zip", "library/foreign.iso", "artwork/other-index.zip"])
def test_data_removal_rejects_unknown_or_acquired_files_before_any_deletion(tmp_path, relative):
    parent, layout, archive = data(tmp_path)
    unknown = layout.root / relative
    unknown.write_bytes(b"game or user supplied file")
    with pytest.raises(ValueError, match="retained"):
        remove_standard_data(parent, confirmed=True, confirm_data_loss=True)
    assert unknown.exists() and layout.library_database().exists()
    assert (archive / "game.iso").read_bytes() == b"irreplaceable"

def test_scheduling_preferences_are_owned_removable_state(tmp_path):
    from game_archive_manager.library.persistent_pipeline import PersistentPipeline
    parent, layout, archive = data(tmp_path)
    with PersistentPipeline(layout.queue_database()) as pipeline:
        pipeline.configure_scheduling("auto", shared_volume=True)
        pipeline.set_stage_paused("artwork",True)
    remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
    assert not layout.root.exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"


def test_unknown_scheduling_mode_prevents_data_removal(tmp_path):
    import json
    parent, layout, archive = data(tmp_path)
    state=layout.queue_database().with_suffix(".sqlite3.stage-control.json")
    state.write_text(json.dumps({"format":1,"paused":[],"mode":"unknown"}),encoding="ascii")
    with pytest.raises(ValueError,match="Unknown stage control"):
        remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
    assert state.exists() and layout.library_database().exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"


def test_artwork_retry_marker_is_owned_removable_state(tmp_path):
    from game_archive_manager.library.artwork_retry_policy import mark_retried
    parent, layout, archive = data(tmp_path)
    mark_retried(layout)
    remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
    assert not layout.root.exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"


def test_unknown_artwork_retry_marker_prevents_data_removal(tmp_path):
    from game_archive_manager.library.artwork_retry_policy import MARKER
    parent, layout, archive = data(tmp_path)
    marker = layout.directory("queues") / MARKER
    marker.write_bytes(b"unrecognized evidence")
    with pytest.raises(ValueError):
        remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
    assert marker.read_bytes()==b"unrecognized evidence"
    assert layout.library_database().exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"



def detached_data_removal(tmp_path, parent):
    """Stage the same independent app package as the Windows uninstaller."""
    import json
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    import game_archive_manager
    from game_archive_manager.core.maintenance_worker import build_worker
    from game_archive_manager.core.portable_bootstrap import inventory
    root=tmp_path/"source-package"
    site=root/"app/site"
    python=root/"app/python"
    python.mkdir(parents=True)
    (python/"python.exe").write_bytes(b"synthetic interpreter fixture")
    shutil.copytree(Path(game_archive_manager.__file__).parent,site/"game_archive_manager",
                    ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
    (root/"portable-manifest.json").write_text(json.dumps({"python":inventory(python)}),encoding="ascii")
    worker=tmp_path/"independent-worker"
    worker.mkdir()
    _,worker_site=build_worker(root,site,worker)
    code=(
        "import sys; sys.path.insert(0,sys.argv.pop(1)); "
        "from pathlib import Path; "
        "from game_archive_manager.core.standard_data_removal import remove_standard_data; "
        "from game_archive_manager.library.managed_tools import removal_entries; "
        "from game_archive_manager.library.legacy_cleanup import removal_entries; "
        "remove_standard_data(Path(sys.argv[1]),confirmed=True,confirm_data_loss=True); "
        "assert 'PySide6' not in sys.modules"
    )
    child=subprocess.run([sys.executable,"-I","-S","-B","-c",code,str(worker_site),str(parent)],
                         cwd=worker,capture_output=True,text=True,timeout=120)
    assert child.returncode==0,child.stdout+child.stderr
