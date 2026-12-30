"""Real QtWebEngine visible-page input against generated loopback fixtures only.

Each browser scenario has its own process so native failures cannot be hidden by
Python assertions or contaminate the rest of the application regression suite.
"""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic
from unittest.mock import patch

import pytest

_CASES = ("defer_without_download", "visible_click_queue", "unknown_length_click",
          "typed_and_programmatic_refused", "foreign_page_refused", "ungranted_http_during_visible_link", "stale_candidate",
          "close_while_authorizing", "independent_visible_reviews", "independent_visible_progress_after_load",
          "main_panel_handoff",
          "hidden_view_refused", "unexpected_view_destruction", "visible_pause", "visible_pause_unknown", "visible_control_drift", "visible_cancel_drift")


@pytest.mark.parametrize("scenario", _CASES)
def test_actual_visible_review(scenario):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), scenario],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert f"PASS {scenario}" in result.stdout


def test_generated_document_escapes_all_reviewed_fields():
    from game_archive_manager.library.fixture_qt_download import _review_document
    document = _review_document('<script>alert("x")</script>', 'id"><img src=x>',
                                "<source>", "/generated/safe").decode("utf-8")
    assert "<script>" not in document and "<img" not in document
    assert "&lt;script&gt;" in document and "id&quot;&gt;&lt;img" in document
    assert "&lt;source&gt;" in document
    assert 'href="/generated/safe"' in document


def _run(name):
    from http.client import HTTPConnection
    from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt, QUrl
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from shiboken6 import isValid
    from game_archive_manager.library import fixture_qt_download as module, decision_journal, manual_decision_demo
    from game_archive_manager.library.fixture_qt_download import FixtureQtDownload
    from game_archive_manager.library.fixture_qt_review_window import GeneratedSourceReviewWindow
    from game_archive_manager.library.fixture_qt_managed_review_demo import NativeManagedReviewDemo, NativeManagedReviewPanel
    from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
    from game_archive_manager.library.queue_dashboard import capture_queue_dashboard
    from test_fixture_managed_review import FixtureManagedReviewTests, DEV, CONFIRM

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    case = FixtureManagedReviewTests(methodName="test_synthetic_only_and_capture_is_read_only")
    case.setUp()
    sessions = []
    windows = []

    def wait(predicate, timeout=10):
        end = monotonic() + timeout
        while monotonic() < end:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(15)
        raise AssertionError(f"Visible fixture timed out: {[s.status for s in sessions]}")

    def drain_deletions():
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()

    def create(index=0, *, allow_progress_drift=False, after_ready=None, **kwargs):
        page, request, inputs = case.prepare(index)
        session = FixtureQtDownload(case.review, page, request, **inputs, **DEV,
                                    visible_review=True, hold_response=True, **kwargs)
        sessions.append(session)
        window = GeneratedSourceReviewWindow(session, **DEV)
        windows.append(window)
        window.open(**CONFIRM)
        wait(lambda: session.status.phase != "review_loading")
        assert session.status.phase == "review_ready", session.status
        assert session._response.review_served and not session._response.served
        if after_ready is not None:
            after_ready()
        row = case.row(index)
        assert row.row.flag.transfer is None and row.row.flag.session_open
        assert row.row.flag.status == "review_open"
        assert row.callback is not None and row.callback.request is request
        assert row.callback.phase == "prepared"
        if row.kind == "reconciliation_required" and allow_progress_drift:
            # A fresh native event can advance the global revision after the
            # exact page's load-time refresh. Only an unchanged unbound review
            # with proved unrelated byte progress is an admissible test state.
            # Do not refresh here: the actual visible click must still prove
            # the plan, candidate, capacity and current binding itself.
            prior = case.review._bridge._request(page, request).planned.choice.row
            assert prior.revision < row.row.revision
            assert replace(prior, revision=row.row.revision) == row.row
            assert case.journal.only_unrelated_stream_progress_since(
                page.flag_id, prior.revision, expected_revision=row.row.revision, **DEV)
        else:
            assert row.kind == "prepared", row
        return session, window

    def click(window):
        # Actual mouse input on the visible WebEngineView, not runJavaScript,
        # synthetic callback injection, or programmatic page.download().
        wait(lambda: window.view.focusProxy() is not None)
        QTest.qWait(250)
        QTest.mouseClick(window.view.focusProxy(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, QPoint(120, 150))

    def active(session, window):
        click(window)
        wait(lambda: session.status.phase not in ("review_ready", "awaiting_request"))
        assert session.status.phase == "active", session.status
        assert session._authorized_link and session._response.served and session._accepted_native
        assert session._native.page() is session._page

    def close_window(session, window):
        assert window.close()
        drain_deletions()
        wait(lambda: session._visible_view is None)

    def complete(session):
        session.release_response(**CONFIRM)
        wait(lambda: session.status.phase != "active")
        assert session.status.phase == "completed", session.status

    def cleanup():
        # Close visible windows before deleting their separately owned pages.
        for window in reversed(windows):
            if isValid(window) and not window._closed:
                assert window.close()
        drain_deletions()
        for session in sessions:
            if session.status.phase == "active":
                session.cancel(**CONFIRM)
            elif session.status.phase in ("review_loading", "review_ready", "awaiting_request"):
                session.close_review(**CONFIRM)
            wait(lambda: session.can_dispose)
            session.dispose(**CONFIRM)
        drain_deletions()

    try:
        with TemporaryDirectory(prefix="gam-visible-native-tests-") as root, \
             patch.object(module, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)):
            try:
                if name == "defer_without_download":
                    session, window = create()
                    assert not session._page.settings().testAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled)
                    with pytest.raises(ValueError):
                        session.start(**CONFIRM)
                    # Even a direct local HTTP request cannot get the generated
                    # response until the exact visible navigation grants it.
                    conn = HTTPConnection(session._response.url.host(), session._response.url.port(), timeout=3)
                    try:
                        conn.request("GET", session._response.url.path())
                        result = conn.getresponse()
                        assert result.status == 404
                        result.read()
                    finally:
                        conn.close()
                    assert not session._response.served
                    close_window(session, window)
                    assert session.status.phase == "deferred"
                    assert case.row().row.flag.status == "deferred"
                    assert case.row().row.flag.transfer is None and not session._output.exists()

                elif name in ("visible_click_queue", "unknown_length_click"):
                    session, window = create(report_total=name != "unknown_length_click")
                    active(session, window)
                    if name == "unknown_length_click":
                        assert session._native.totalBytes() <= 0 and session.status.reported_total_bytes is None
                    close_window(session, window)
                    assert case.row().kind == "started" and not case.row().row.flag.session_open
                    complete(session)
                    assert session._output.read_bytes() == case.payload
                    journal = PersistentJobJournal.create(case.store, **DEV)
                    try:
                        assert case.row().row.flag.status == "verification_pending"
                        session.verify(**CONFIRM)
                        case.review.prepare_queue(case.row(), journal, **CONFIRM)
                        assert not journal.history()
                        case.review.reconcile_queue(case.row(), journal, **CONFIRM)
                        case.review.reconcile_queue(case.row(), journal, **CONFIRM)
                        assert len(journal.history()) == 1
                        assert len(capture_queue_dashboard(journal, **DEV).rows(kind="extract")) == 1
                        assert not case.store.outstanding
                    finally:
                        journal.close()

                elif name == "typed_and_programmatic_refused":
                    session, window = create()
                    session._page.load(session._response.url)
                    wait(lambda: session.status.rejected_navigations >= 1)
                    session._page.download(session._response.url, "unapproved.zip")
                    QTest.qWait(200)
                    other = QUrl(session._response.origin.toString() + "unrelated")
                    session._page.load(other)
                    wait(lambda: session.status.rejected_navigations >= 2)
                    assert not session._response.served and not session._authorized_link
                    assert case.row().row.flag.transfer is None
                    assert session.status.phase == "review_ready"
                    active(session, window)
                    close_window(session, window)
                    complete(session)

                elif name == "foreign_page_refused":
                    session, window = create()
                    foreign = QWebEnginePage(session._profile, session._profile)
                    try:
                        foreign.load(session._response.review_url)
                        foreign.download(session._response.url, "foreign.zip")
                        QTest.qWait(200)
                        assert not session._response.served and case.row().row.flag.transfer is None
                        calls = []
                        def foreign_attempt():
                            if session.status.phase == "awaiting_request" and not calls:
                                calls.append(True)
                                foreign.download(session._response.url, "foreign.zip")
                        session.changed.connect(foreign_attempt)
                        active(session, window)
                        wait(lambda: session.status.rejected_requests >= 2)
                        assert calls and session._native.page() is session._page
                        assert session.status.phase == "active"
                        close_window(session, window)
                        complete(session)
                    finally:
                        foreign.deleteLater()
                        drain_deletions()

                elif name == "ungranted_http_during_visible_link":
                    session, window = create()
                    checked = []
                    def ungranted():
                        if session.status.phase == "awaiting_request" and not checked:
                            # Server is armed but the actual Qt link has not
                            # been intercepted yet. Raw HTTP requests must not
                            # consume the reviewed response even now.
                            for headers in ({}, {"X-GAM-Generated-Grant": "invalid"}):
                                conn = HTTPConnection(session._response.url.host(),
                                                      session._response.url.port(), timeout=3)
                                try:
                                    conn.request("GET", session._response.url.path(), headers=headers)
                                    result = conn.getresponse()
                                    assert result.status == 404
                                    result.read()
                                finally:
                                    conn.close()
                            assert not session._response.served
                            checked.append(True)
                    session.changed.connect(ungranted)
                    active(session, window)
                    assert checked and session._guard.visible_link_granted
                    close_window(session, window)
                    complete(session)
                    assert session._output.read_bytes() == case.payload

                elif name == "stale_candidate":
                    session, window = create()
                    case.review.open_review(case.row(1).row, **CONFIRM)
                    click(window)
                    wait(lambda: session.status.phase != "review_ready")
                    assert session.status.phase == "reconciliation_required"
                    assert not session._response.served and not session._accepted_native
                    assert case.row().row.flag.transfer is None
                    close_window(session, window)
                    assert case.row().row.flag.status == "deferred"

                elif name == "close_while_authorizing":
                    session, window = create()
                    def close_on_grant():
                        if session.status.phase == "awaiting_request":
                            assert window.close()
                    session.changed.connect(close_on_grant)
                    click(window)
                    wait(lambda:session.status.phase=="deferred")
                    drain_deletions()
                    assert not session._response.served and not session._accepted_native
                    assert case.row().row.flag.transfer is None

                elif name in ("independent_visible_reviews", "independent_visible_progress_after_load"):
                    first, first_window = create()
                    if name == "independent_visible_progress_after_load":
                        original_observe = first._observe

                        def defer_observation():
                            # Delay delivery of genuine native observations,
                            # never manufacture a callback or byte count.
                            first._queued = False

                        with patch.object(first, "_observe", defer_observation):
                            active(first, first_window)
                            wait(lambda: first._native.totalBytes() == len(case.payload)
                                 and first._native.receivedBytes() > 0)
                            close_window(first, first_window)
                            before = case.journal.snapshot(**DEV).revision

                            def late_native_progress():
                                assert case.row(1).kind == "prepared"
                                revision = case.journal.snapshot(**DEV).revision
                                original_observe()
                                assert first.status.phase == "active"
                                assert first.status.received_bytes > 0
                                assert case.journal.snapshot(**DEV).revision > revision
                                assert case.row(1).kind == "reconciliation_required"
                                assert case.row(1).row.flag.transfer is None

                            second, second_window = create(1, allow_progress_drift=True,
                                                           after_ready=late_native_progress)
                            assert case.journal.snapshot(**DEV).revision > before
                    else:
                        active(first, first_window)
                        wait(lambda:first.status.reported_total_bytes == len(case.payload))
                        close_window(first, first_window)
                        second, second_window = create(1, allow_progress_drift=True)
                    active(second, second_window)
                    assert first._profile is not second._profile and first._page is not second._page
                    assert first._response.url != second._response.url
                    close_window(second, second_window)
                    second.cancel(**CONFIRM)
                    wait(lambda:second.status.phase=="cancelled")
                    assert case.row(1).row.flag.status == "cancelled" and case.row().kind == "started"
                    complete(first)
                    first.verify(**CONFIRM)
                    assert case.row().row.flag.status == "extraction_intent_ready"

                elif name in ("main_panel_handoff", "visible_pause", "visible_pause_unknown",
                              "visible_control_drift", "visible_cancel_drift"):
                    with patch.object(manual_decision_demo, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)), \
                         patch.object(decision_journal, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)):
                        driver = NativeManagedReviewDemo(**DEV)
                    panel = NativeManagedReviewPanel(driver, **DEV)
                    panel.resize(1250, 480)
                    panel.show()
                    try:
                        panel.table.setCurrentCell(0, 0)
                        panel.open_button.click()
                        panel.candidates.setCurrentIndex(1)
                        if name == "visible_pause_unknown":
                            panel.unknown_total.setChecked(True)
                        panel.prepare_button.click()
                        assert panel.visible_button.isEnabled()
                        panel.visible_button.click()
                        session = driver.session_for(panel.selected())
                        window = driver.window_for(panel.selected())
                        wait(lambda:session.status.phase=="review_ready")
                        assert not driver.generated.queue.history()
                        assert not panel.start_button.isEnabled()
                        assert not panel.close()
                        initial = []
                        def observe_initial():
                            if session.status.phase == "active" and not initial:
                                initial.append(session._item())
                        session.changed.connect(observe_initial)
                        active(session, window)
                        session.changed.disconnect(observe_initial)
                        drift = name in ("visible_control_drift", "visible_cancel_drift")
                        if drift:
                            assert initial and initial[0].callback.last_sequence == 0
                            wait(lambda: session._item().callback.last_sequence > 0)
                            panel.refresh()
                            newest = panel.selected()
                            assert newest.row.revision > initial[0].row.revision
                            # Exact stale item from before a real browser progress
                            # callback arrived. Exercise the real button path.
                            from game_archive_manager.library.fixture_qt_managed_review_demo import _same_live_transfer
                            assert _same_live_transfer(initial[0], newest, session._request_handle)
                            bad_flag = replace(initial[0].row.flag, session_open=False)
                            bad_item = replace(initial[0], row=replace(initial[0].row, flag=bad_flag))
                            with pytest.raises(ValueError, match="changed"):
                                driver.pause(bad_item)
                            with pytest.raises(ValueError, match="changed"):
                                driver.release(replace(initial[0], reconciliation_required=True))
                            assert not session._native.isPaused()
                            def click_stale(button, item):
                                panel._rows = tuple(item if r.row.flag.flag_id == item.row.flag.flag_id else r
                                                    for r in panel._rows)
                                assert panel.selected() == item and button.isEnabled()
                                button.click()
                                assert not panel.feedback.text().startswith("Action refused"), panel.feedback.text()
                            click_stale(panel.pause_button, initial[0])
                            wait(lambda: session.status.paused and panel.resume_button.isEnabled())
                            panel.close_button.click()
                            wait(lambda: session._visible_view is None and not driver._windows)
                            assert not panel.selected().row.flag.session_open
                            paused_row = panel.selected()
                            # Another exact saved review changes the shared journal
                            # revision without touching this registered request.
                            panel.table.setCurrentCell(1, 0)
                            panel.open_button.click()
                            panel.close_button.click()
                            panel.table.setCurrentCell(0, 0)
                            assert panel.selected().row.revision > paused_row.row.revision
                            if name == "visible_cancel_drift":
                                click_stale(panel.cancel_button, paused_row)
                                wait(lambda: session.status.phase == "cancelled")
                                assert session._native.isFinished()
                                assert panel.close()
                            else:
                                click_stale(panel.resume_button, paused_row)
                                wait(lambda: not session.status.paused and panel.release_button.isEnabled())
                                assert session._native.id() == session.status.native_request_id
                                click_stale(panel.release_button, paused_row)
                                wait(lambda: panel.verify_button.isEnabled())
                                assert session._output.read_bytes() == driver.generated.payload
                                with pytest.raises(ValueError):
                                    driver.pause(paused_row)
                                panel.verify_button.click()
                                panel.prepare_queue_button.click()
                                panel.enqueue_button.click()
                                assert len(driver.generated.queue.history()) == 1
                                assert panel.close()
                        else:
                            paused = name.startswith("visible_pause")
                            if paused:
                                wait(lambda: panel.pause_button.isEnabled())
                                assert not panel.resume_button.isEnabled()
                                if name == "visible_pause":
                                    wait(lambda: session.status.reported_total_bytes is not None)
                                panel.refresh()
                                panel.pause_button.click()
                                wait(lambda: session.status.paused and panel.resume_button.isEnabled())
                                assert session._native.isPaused() and not panel.release_button.isEnabled()
                                assert not panel.pause_button.isEnabled() and panel.cancel_button.isEnabled()
                                assert panel.table.item(0, 2).text() == "Download paused"
                                if name == "visible_pause_unknown":
                                    assert session.status.reported_total_bytes is None
                                    assert panel.table.cellWidget(0, 4) is None
                                    assert "Paused" in panel.table.item(0, 4).text()
                                else:
                                    assert "Paused" in panel.table.cellWidget(0, 4).format()
                                assert not panel.close()
                            panel.close_button.click()
                            wait(lambda:session._visible_view is None)
                            assert not panel.selected().row.flag.session_open
                            assert panel.release_button.isEnabled() == (not paused)
                            panel.table.setCurrentCell(1, 0)
                            assert not panel.resume_button.isEnabled() and not panel.pause_button.isEnabled()
                            panel.open_button.click()
                            panel.close_button.click()
                            assert panel.selected().row.flag.status=="deferred"
                            panel.table.setCurrentCell(0, 0)
                            if paused:
                                assert panel.resume_button.isEnabled() and session._native.isPaused()
                                panel.resume_button.click()
                                wait(lambda: panel.pause_button.isEnabled() and panel.release_button.isEnabled())
                                assert not session._native.isPaused() and not panel.resume_button.isEnabled()
                            panel.release_button.click()
                            wait(lambda:panel.verify_button.isEnabled())
                            panel.verify_button.click()
                            panel.prepare_queue_button.click()
                            panel.enqueue_button.click()
                            assert panel.selected().row.flag.status=="extraction_queued"
                            assert len(driver.generated.queue.history())==1
                            assert driver.generated.unchanged()
                            assert panel.close()
                    finally:
                        for visible in list(driver._windows.values()):
                            if isValid(visible):
                                visible.close()
                        drain_deletions()
                        for native in list(driver._sessions.values()):
                            if native.status.phase == "active":
                                native.cancel(**CONFIRM)
                            wait(lambda:native.can_dispose)
                        driver.close()
                        if isValid(panel) and not panel._closing:
                            panel.close()
                        driver.deleteLater()
                        drain_deletions()

                elif name == "hidden_view_refused":
                    session, window = create()
                    window.hide()
                    assert not session._accept_visible_navigation(session._response.url,
                        QWebEnginePage.NavigationType.NavigationTypeLinkClicked, True)
                    assert not session._response.served and not session._authorized_link
                    assert session.status.phase == "review_ready"
                    window.show()
                    close_window(session, window)

                elif name == "unexpected_view_destruction":
                    session, window = create()
                    window.view.deleteLater()
                    drain_deletions()
                    wait(lambda:session._visible_view is None)
                    assert session.status.phase == "refused"
                    assert case.row().row.flag.transfer is None and session.review_open
                    assert not session._response.served
                    close_window(session, window)
                    assert case.row().row.flag.status == "deferred"

                else:
                    raise ValueError("Unknown visible test scenario")
            finally:
                cleanup()
        case.tearDown()
    finally:
        case.doCleanups()
    print(f"PASS {name}", flush=True)


if __name__ == "__main__":
    _run(sys.argv[1])
