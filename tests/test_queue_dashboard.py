"""Read-only queue dashboard checks over disposable durable fixture histories."""
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QAbstractItemView

from game_archive_manager.library.queue_dashboard import (
    capture_queue_dashboard, claim_status, validate_dashboard_update,
)
from game_archive_manager.library.queue_dashboard_panel import QueueDashboardPanel
from test_dual_engine_planner import request, reserve
from test_persistent_job_journal import journal, queue, transition, backup_paths
from test_persistent_storage_reservations import store, admit, release, backups
from test_storage_reservation import A, B, SA, SB
from test_dual_engine_queue_panel import app


def capture(journal):
    return capture_queue_dashboard(journal, development_mode=True)


def files(journal, store):
    return (journal.store.path.read_bytes(), store.store.path.read_bytes(),
            backup_paths(journal), backups(store))


def test_empty_snapshot_and_explicit_opt_in(journal, app):
    snap = capture(journal)
    assert snap.rows() == ()
    assert dict(snap.engine_counts) == {"download": 0, "extract": 0}
    assert not any(dict(snap.status_counts).values())
    with pytest.raises(PermissionError):
        capture_queue_dashboard(journal, development_mode=1)
    with pytest.raises(ValueError):
        capture_queue_dashboard(object(), development_mode=True)
    with pytest.raises(ValueError, match="filters"):
        snap.rows(kind="wrong")
    with pytest.raises(ValueError, match="filters"):
        snap.rows(status="running")
    with pytest.raises(PermissionError):
        QueueDashboardPanel(snap)
    with pytest.raises(ValueError):
        QueueDashboardPanel(object(), development_mode=True)
    panel = QueueDashboardPanel(snap, development_mode=True)
    try:
        assert panel.table.rowCount() == 0
        assert "Showing 0 of 0" in panel.summary.text()
        assert panel.details.toPlainText() == "No job selected."
        assert "No recorded reconciliation blockers" in panel.blockers.toPlainText()
    finally:
        panel.close()


def test_fifo_filters_and_exact_claim_evidence(journal, store):
    queue(journal, request("z-first"), "download")
    claim = reserve(journal, store, request("a-second"), "download", (SA,))
    reserve(journal, store, request("b-extract", B), "extract", (SB,))
    before = files(journal, store)
    snap = capture(journal)
    assert [r.job.demand.job_id for r in snap.rows()] == ["z-first", "a-second", "b-extract"]
    assert [r.status for r in snap.rows()] == ["awaiting_reservation", "waiting_fifo", "proposed"]
    assert [r.job.demand.job_id for r in snap.rows(kind="download")] == ["z-first", "a-second"]
    assert snap.rows(kind="extract", status="waiting_fifo") == ()
    assert snap.rows(status="waiting_fifo")[0].claim == claim
    assert claim_status(snap.rows()[0]) == "not outstanding"
    assert claim_status(snap.rows()[1]) == "matching outstanding claim"
    assert dict(snap.engine_counts) == {"download": 2, "extract": 1}
    assert sum(dict(snap.status_counts).values()) == 3
    assert files(journal, store) == before


def test_filters_show_unknown_and_zero_budgets_without_editing(journal, store, app):
    req = request("first")
    req = replace(req, output=replace(req.output, bytes_required=None))
    queue(journal, req, "download")
    claim = reserve(journal, store, request("extract", B), "extract", (SB,))
    before = files(journal, store)
    panel = QueueDashboardPanel(capture(journal), development_mode=True)
    try:
        assert panel.table.rowCount() == 2
        assert panel.table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
        assert not panel.table.isSortingEnabled()
        panel.table.setCurrentCell(0, 1)
        details = panel.details.toPlainText()
        assert "output: unknown bytes" in details
        assert "download: 0 bytes" in details
        assert "not live worker evidence" in details
        panel.kind_filter.setCurrentText("extract")
        assert panel.table.rowCount() == 1
        assert panel.table.item(0, 1).text() == "extract"
        assert claim.reservation_id in panel.details.toPlainText()
        assert "Showing 1 of 2" in panel.summary.text()
        panel.status_filter.setCurrentText("waiting_fifo")
        assert panel.table.rowCount() == 0
        assert panel.details.toPlainText() == "No job selected."
        assert files(journal, store) == before
    finally:
        panel.close()


def test_unresolved_and_released_attempts_are_not_live_workers(journal, store, app):
    claim = reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second", B), "extract", (SB,))
    transition(journal, "start", job="first")
    snap = capture(journal)
    panel = QueueDashboardPanel(snap, development_mode=True)
    try:
        assert panel.table.item(0, 3).text() == "started"
        assert panel.table.item(0, 4).text() == "unresolved"
        assert panel.table.item(1, 4).text() == "blocked_reconciliation"
        assert "unresolved_attempt:first" in panel.blockers.toPlainText()
        transition(journal, "stop", job="first", outcome="failed")
        release(store, claim)
        current = capture(journal)
        before = files(journal, store)
        panel.set_snapshot(current)
        assert panel.table.item(0, 3).text() == "stopped"
        assert panel.table.item(0, 5).text() == "not outstanding"
        assert panel.table.item(0, 6).text() == "failed"
        assert "unresolved_attempt:first" in panel.blockers.toPlainText()
        assert "Recorded outcome: failed" in panel.details.toPlainText()
        with pytest.raises(ValueError, match="backwards"):
            panel.set_snapshot(snap)
        assert panel.table.item(0, 3).text() == "stopped"
        assert files(journal, store) == before
    finally:
        panel.close()


def test_unmatched_claim_blockers_remain_visible_under_filters(journal, store, app):
    token = reserve(journal, store, request("missing"), "download", (SA,))
    release(store, token)
    queue(journal, request("conflict", B), "extract")
    assert admit(store, request("conflict", B), scopes=(SB,)).decision.admitted
    assert admit(store, request("orphan"), scopes=(SA,)).decision.admitted
    snap = capture(journal)
    before = files(journal, store)
    panel = QueueDashboardPanel(snap, development_mode=True)
    try:
        assert "reservation_mismatch:missing" in panel.blockers.toPlainText()
        assert "unmatched_claim:conflict" in panel.blockers.toPlainText()
        assert "unmatched_claim:orphan" in panel.blockers.toPlainText()
        panel.kind_filter.setCurrentText("extract")
        assert panel.table.item(0, 5).text() == "conflicting outstanding claim"
        assert "Conflicting claim output: 10 bytes" in panel.details.toPlainText()
        panel.status_filter.setCurrentText("proposed")
        assert panel.table.rowCount() == 0
        assert "unmatched_claim:orphan" in panel.blockers.toPlainText()
        assert files(journal, store) == before
    finally:
        panel.close()


def test_snapshot_replacement_requires_same_identity_and_consistent_revisions(journal):
    initial = capture(journal)
    queue(journal, request("new"), "download")
    current = capture(journal)
    assert validate_dashboard_update(initial, current) is current
    assert validate_dashboard_update(current, current) is current
    with pytest.raises(ValueError, match="backwards"):
        validate_dashboard_update(current, initial)
    foreign = replace(current, plan=replace(current.plan, journal_id="another"))
    with pytest.raises(ValueError, match="another store"):
        validate_dashboard_update(current, foreign)
    inconsistent = replace(current, plan=replace(current.plan, rows=()))
    with pytest.raises(ValueError, match="identical revisions"):
        validate_dashboard_update(current, inconsistent)
    with pytest.raises(ValueError, match="Exact"):
        validate_dashboard_update(current, object())


def test_changed_history_refuses_capture(journal, monkeypatch):
    original = journal._evidence
    calls = 0

    def changed():
        nonlocal calls
        calls += 1
        history, ledger = original()
        if calls == 2:
            return history, (*ledger, object())
        return history, ledger

    monkeypatch.setattr(journal, "_evidence", changed)
    with pytest.raises(ValueError, match="changed"):
        capture(journal)
