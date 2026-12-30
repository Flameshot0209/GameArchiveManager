"""The installed interpreter must never silently start a source checkout child."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from game_archive_manager.core import runtime_child as m


def test_source_child_command_unchanged():
    assert m.runtime_module_command("game_archive_manager.core.setup_assessment", ["--help"]) == (
        sys.executable, ["-B", "-m", "game_archive_manager.core.setup_assessment", "--help"])


def test_isolated_child_bootstrap_propagates_exact_import_root(tmp_path):
    site = Path(m.__file__).resolve().parents[2]
    code = """
import pathlib, subprocess, sys
site=pathlib.Path(sys.argv[1])
sys.path.insert(0,str(site))
from game_archive_manager.core.runtime_child import runtime_module_command
program,args=runtime_module_command('game_archive_manager.core.runtime_benchmark',['--help'])
assert args[:4]==['-I','-S','-B','-c']
assert pathlib.Path(args[5])==site
result=subprocess.run([program,*args],capture_output=True,text=True,timeout=30)
assert result.returncode==0 and '--confirm-new-generated-runtime' in result.stdout,result.stderr
"""
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(site)],
                            env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr


def test_child_refuses_unapproved_module(tmp_path):
    with pytest.raises(ValueError):
        m.isolated_module_command(tmp_path.resolve(), "os", [])
