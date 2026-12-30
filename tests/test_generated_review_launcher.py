"""Explicit generated workspace CLI — subprocess lifecycle and scope checks."""
import os
from pathlib import Path
import subprocess
import sys


def _launch(tmp_path, *args):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu",
               PYTHONDONTWRITEBYTECODE="1", TEMP=str(tmp_path),
               TMP=str(tmp_path), TMPDIR=str(tmp_path))
    return subprocess.run([sys.executable, "-B", "-m",
        "game_archive_manager.library.generated_acquisition_workspace", *args],
        env=env, capture_output=True, text=True, timeout=60)


def test_smoke_opens_and_closes_only_generated_workspace(tmp_path):
    result = _launch(tmp_path, "--development-mode", "--smoke")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    paths = [Path(line.split("=", 1)[1]) for line in lines if line.startswith("GENERATED_REVIEW_LIBRARY=")]
    assert len(paths) == 1
    assert paths[0].is_file() and paths[0].resolve().is_relative_to(tmp_path.resolve())
    assert lines.count("GENERATED_ACQUISITION_SMOKE_CLOSED") == 1


def test_missing_development_mode_refuses_before_creating_fixtures(tmp_path):
    result = _launch(tmp_path, "--smoke")
    assert result.returncode != 0 and "--development-mode" in result.stderr
    assert "GENERATED_REVIEW_LIBRARY=" not in result.stdout
    assert "GENERATED_ACQUISITION_SMOKE_CLOSED" not in result.stdout
    assert not list(tmp_path.iterdir())
