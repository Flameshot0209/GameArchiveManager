"""Exercise actual scoped import, committed recovery-copy, CSV and XLSX exports."""
import json
import pytest

from game_archive_manager.library.generated_library_benchmark import run_library_benchmark

DEV = {"development_mode": True, "confirmed": True}


@pytest.mark.parametrize("mode,profile", [("standard", "conservative"), ("portable", "balanced")])
def test_actual_generated_library_workload(tmp_path, mode, profile):
    root = tmp_path.resolve(strict=True) / "new library benchmark"
    report, path = run_library_benchmark(root, mode, profile, rows=3, **DEV)
    assert report["status"] == "passed" and report["imported_games"] == 3
    assert report["source_unchanged"] and report["backup_copy_verified"]
    assert report["recovery_status"] == "committed"
    assert report["import_rows_per_second"] > 0
    assert set(report["exports"]) == {"csv", "xlsx"}
    assert all(export["console_versions"] == 3 for export in report["exports"].values())
    assert json.loads(path.read_text()) == report and path.is_relative_to(root)
    assert str(root).replace("\\", "\\\\") not in path.read_text()
    assert list(root.rglob("import-target.sqlite3")) and list(root.rglob("library.xlsx"))
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        run_library_benchmark(root, mode, profile, rows=1, **DEV)
    assert path.read_bytes() == original


@pytest.mark.parametrize("profile,rows", [("performance", 1), ("balanced", 0), ("conservative", 129), ("balanced", True)])
def test_library_benchmark_refuses_unqualified_or_unbounded(tmp_path, profile, rows):
    root = tmp_path.resolve(strict=True) / "refused"
    with pytest.raises(ValueError):
        run_library_benchmark(root, "portable", profile, rows=rows, **DEV)
    assert not root.exists()


def test_library_benchmark_requires_confirmation(tmp_path):
    root = tmp_path.resolve(strict=True) / "refused"
    with pytest.raises(PermissionError):
        run_library_benchmark(root, "standard", "conservative", development_mode=True)
    assert not root.exists()
