"""Generated dashboard demonstrations; no real archives or worker authority."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp

import pytest

from game_archive_manager.library import queue_dashboard_demo as demo
from game_archive_manager.library.queue_dashboard_panel import QueueDashboardPanel
from test_dual_engine_queue_panel import app


@pytest.mark.parametrize("scenario", ["ready", "blocked"])
def test_generated_dashboard_has_exact_historical_states(scenario, tmp_path, monkeypatch, app):
    monkeypatch.setattr(demo, "mkdtemp",
                        lambda *, prefix: mkdtemp(prefix=prefix, dir=tmp_path))
    record = demo.create_demo(scenario=scenario, development_mode=True)
    assert record.root.parent == tmp_path.resolve()
    assert record.evidence
    assert all(name.endswith(".sqlite3") for name, _ in record.evidence)
    rows = record.snapshot.rows()
    assert [row.job.demand.job_id for row in rows] == [
        "demo-download-first", "demo-download-next", "demo-extract-shared",
        "demo-extract-unknown", "demo-cancelled",
    ]
    expected = ["proposed", "waiting_fifo", "waiting_shared_volume", "waiting_fifo", "terminal"]
    if scenario == "blocked":
        expected = ["blocked_reconciliation"] * 4 + ["terminal"]
    assert [row.status for row in rows] == expected
    assert [row.job.state for row in rows] == ["reserved"] * 3 + ["queued", "cancelled"]
    assert all(row.job.attempt_id is None for row in rows)
    assert record.snapshot.plan.journal_revision == 9
    assert record.snapshot.plan.reservation_revision == (4 if scenario == "blocked" else 3)
    assert record.snapshot.plan.blockers == (
        ("unmatched_claim:demo-orphan-claim",) if scenario == "blocked" else ())
    panel = QueueDashboardPanel(record.snapshot, development_mode=True)
    try:
        panel.kind_filter.setCurrentText("extract")
        assert panel.table.rowCount() == 3
        panel.table.setCurrentCell(1, 0)
        assert "output: unknown bytes" in panel.details.toPlainText()
        panel.status_filter.setCurrentText("terminal")
        assert panel.table.rowCount() == 1
        assert panel.table.item(0, 1).text() == "demo-cancelled"
        if scenario == "blocked":
            assert "unmatched_claim:demo-orphan-claim" in panel.blockers.toPlainText()
    finally:
        panel.close()
    record.verify_unchanged()


def test_fresh_roots_and_changed_evidence_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, "mkdtemp",
                        lambda *, prefix: mkdtemp(prefix=prefix, dir=tmp_path))
    first = demo.create_demo(development_mode=True)
    second = demo.create_demo(development_mode=True)
    assert first.root != second.root
    assert first.snapshot.plan.journal_id != second.snapshot.plan.journal_id
    assert first.snapshot.plan.reservation_store_id != second.snapshot.plan.reservation_store_id
    # Modify only our disposable generated fixture to check fail-closed evidence.
    (first.root / "unexpected.txt").write_text("changed", encoding="utf-8")
    with pytest.raises(RuntimeError, match="evidence changed"):
        first.verify_unchanged()
    second.verify_unchanged()


def test_invalid_arguments_refused_before_fixture_creation(monkeypatch):
    def forbidden(**kwargs):
        pytest.fail("Unapproved dashboard must not create a fixture")

    monkeypatch.setattr(demo, "mkdtemp", forbidden)
    with pytest.raises(PermissionError):
        demo.create_demo(development_mode=1)
    with pytest.raises(ValueError, match="scenario"):
        demo.create_demo(scenario="invalid", development_mode=True)
    for args in ([], ["--development-mode", "--scenario", "invalid"],
                 ["--development-mode", "--path", "D:\\real-archive"]):
        with pytest.raises(SystemExit) as exc:
            demo.main(args)
        assert exc.value.code == 2


@pytest.mark.parametrize("scenario", ["ready", "blocked"])
def test_actual_module_smoke_filters_closes_and_retains_fixture(scenario, tmp_path):
    env = dict(os.environ, TEMP=str(tmp_path), TMP=str(tmp_path),
               TMPDIR=str(tmp_path), QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-B", "-m", "game_archive_manager.library.queue_dashboard_demo"]
    refused = subprocess.run(cmd + ["--smoke"], env=env,
                             capture_output=True, text=True, timeout=30)
    assert refused.returncode == 2
    assert not tuple(tmp_path.glob("gam-dashboard-demo-*"))
    result = subprocess.run(cmd + ["--development-mode", "--scenario", scenario, "--smoke"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DASHBOARD_DEMO_SMOKE_PASSED" in result.stdout
    roots = tuple(Path(tmp_path).glob("gam-dashboard-demo-*"))
    assert len(roots) == 1 and str(roots[0]) in result.stdout
    assert tuple(roots[0].rglob("*.sqlite3"))
