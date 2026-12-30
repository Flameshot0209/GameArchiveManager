"""Offline-safe patch installer acceptance tests."""
from __future__ import annotations
from pathlib import Path
import shutil
import pytest

from tools.activate_import_intelligence_v020 import REVISIONS, activate, validate_files, digest


def base_tree(tmp_path):
    here=Path(__file__).resolve().parents[1]
    root=tmp_path/'project'
    library=root/'src/game_archive_manager/library'
    payload=root/'tools/import_intelligence_v020_payload'
    library.mkdir(parents=True)
    payload.mkdir(parents=True)
    source_by_name={
        # Originals are included only as SHA-verified fixtures via pre-revision code
        'auto_review.py': here/'src/game_archive_manager/library/auto_review.py',
    }
    for name in REVISIONS:
        shutil.copy2(here/'tools/import_intelligence_v020_payload'/name,payload/name)
    return root,library,payload


def test_installer_payload_checksums(tmp_path):
    _root,_library,payload=base_tree(tmp_path)
    for name,(_old,new) in REVISIONS.items():
        assert digest((payload/name).read_bytes()) == new


def test_installer_refuses_unknown_local_edits_before_writing(tmp_path):
    root,library,payload=base_tree(tmp_path)
    for name in REVISIONS:
        (library/name).write_text('def unexpected(): pass\n',encoding='utf-8')
    before={name:(library/name).read_bytes() for name in REVISIONS}
    with pytest.raises(RuntimeError, match='Unexpected installed version'):
        activate(root=root,check_git=False)
    assert before=={name:(library/name).read_bytes() for name in REVISIONS}
