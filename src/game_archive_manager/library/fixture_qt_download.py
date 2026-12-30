"""Native QtWebEngine request ownership for bounded generated ZIP fixtures.

One off-the-record profile, one exact Qt page, one unguessable loopback URL and
one single-use generated response per prepared review. No external URL,
arbitrary download destination, credentials, production browser, reservation,
or extraction worker is accepted. This is an isolated development boundary,
not a claim of authentication for real websites.
"""
from dataclasses import dataclass, replace
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import stat
from tempfile import mkdtemp
from threading import Condition, Lock, Thread
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QObject, QThread, QTimer, QUrl, Signal
from PySide6.QtWidgets import QApplication
from PySide6.QtWebEngineCore import (QWebEngineDownloadRequest, QWebEnginePage,
    QWebEngineProfile, QWebEngineSettings, QWebEngineUrlRequestInfo, QWebEngineUrlRequestInterceptor)

from .fixture_acquisition_plan import GeneratedSourceArtifact
from .fixture_browser_bridge import FixtureBrowserCallback, FixtureBrowserRequest, FixtureReviewPage
from .fixture_managed_review import FixtureManagedReview
from .persistent_drive_registry import _ordinary_path
from ..core.runtime_run import checked_run
from .native_download_recovery import OUTPUT_NAME, seal_native_download
from .source_adapter import review_fixture_source
from .synthetic_finalization import _read_regular

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_FILENAME = OUTPUT_NAME
_STATE = QWebEngineDownloadRequest.DownloadState


def _review_document(title, candidate_id, source_id, download_path):
    """Static escaped generated content; no scripts, forms, external resources or hidden actions."""
    title, candidate_id, source_id, download_path = (escape(value, quote=True)
        for value in (title, candidate_id, source_id, download_path))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Generated source review</title>
<style>
body {{ margin: 0; background: #f1f5f9; color: #142334; font: 16px system-ui, sans-serif; }}
main {{ margin: 24px; max-width: 720px; background: #fff; border: 1px solid #dbe3ec;
       border-radius: 12px; padding: 24px; }}
small {{ color: #536576; }} h1 {{ margin: 8px 0 16px; font-size: 24px; }}
a {{ display: inline-block; padding: 14px 20px; border-radius: 7px;
     color: #fff; background: #195ba7; font-weight: 600; text-decoration: none; }}
a:focus, a:hover {{ background: #124785; outline: 2px solid #195ba7; outline-offset: 3px; }}
dl {{ margin: 20px 0 0; }} dt {{ color: #536576; font-size: 13px; }} dd {{ margin: 4px 0 12px; overflow-wrap: anywhere; }}
p {{ line-height: 1.55; }}
</style></head><body><main>
<small>Generated source review — local fixture</small>
<h1>{title}</h1>
<a id="confirm-download" href="{download_path}">Confirm generated download</a>
<p>Opening this page does not authorize a transfer. Choose the link only if this is the reviewed candidate.</p>
<dl><dt>Candidate</dt><dd>{candidate_id}</dd><dt>Source</dt><dd>{source_id}</dd></dl>
<p>Only generated test bytes will be transferred. No external website, game archive, or extraction worker is involved.</p>
</main></body></html>""".encode("utf-8")


class _FixtureResponse:
    """Single-use generated review document and ZIP response, only on loopback."""
    def __init__(self, payload, *, hold=False, report_total=True, review_details=None):
        self._payload = payload
        self._path = "/generated/" + uuid4().hex
        self._review_path = None if review_details is None else "/review/" + uuid4().hex
        self._review_html = None if review_details is None else _review_document(*review_details, self._path)
        # For visible reviews only the interceptor's exact single-use link
        # grant may consume the server response. A loopback GET or a blocked
        # foreign-page callback cannot claim this capability.
        self._download_token = None if review_details is None else uuid4().hex
        self._lock = Lock()
        self._condition = Condition(self._lock)
        self._released = not hold
        self._paused = False
        self._served = False
        self._review_served = False
        self._review_armed = False
        self._download_armed = False
        self._closed = False
        self._thread = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def do_GET(self):
                with fixture._lock:
                    valid = (not fixture._closed and self.headers.get_all("Host") == [fixture._host]
                             and all(self.headers.get(name) is None for name in
                                     ("Range", "Authorization", "Proxy-Authorization")))
                    document = (valid and fixture._review_armed and not fixture._review_served
                                and self.path == fixture._review_path)
                    download = (valid and fixture._download_armed and not fixture._served
                                and self.path == fixture._path
                                and (fixture._download_token is None or
                                     self.headers.get_all("X-GAM-Generated-Grant") == [fixture._download_token]))
                    if document:
                        fixture._review_served = True
                        fixture._review_armed = False
                    elif download:
                        fixture._served = True
                        fixture._download_armed = False
                if not document and not download:
                    self.send_error(404)
                    return
                try:
                    if document:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(fixture._review_html)))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.end_headers()
                        self.wfile.write(fixture._review_html)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Disposition", "attachment; filename=generated.zip")
                    if report_total:
                        self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    split = max(1, len(payload) // 2)
                    self.wfile.write(payload[:split])
                    self.wfile.flush()
                    if fixture._wait_for_release(30):
                        with fixture._lock:
                            if fixture._closed:
                                return
                        self.wfile.write(payload[split:])
                        self.wfile.flush()
                except OSError:
                    pass  # Native Qt cancellation/interruption remains independently observed.

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._host = f"127.0.0.1:{self._server.server_port}"
        self.url = QUrl("http://" + self._host + self._path)
        self.review_url = None if self._review_path is None else QUrl("http://" + self._host + self._review_path)
        self.origin = QUrl("http://" + self._host + "/")

    @property
    def served(self):
        with self._lock:
            return self._served

    @property
    def review_served(self):
        with self._lock:
            return self._review_served

    def start(self):
        if self._thread is not None or self._closed:
            raise ValueError("Generated response is single-use.")
        self._thread = Thread(target=lambda: self._server.serve_forever(poll_interval=.05),
                              daemon=True, name="gam-generated-browser-http")
        self._thread.start()

    def authorize_review(self):
        with self._lock:
            if self._closed or self._review_path is None or self._review_served or self._review_armed:
                raise ValueError("Exact single-use generated review document required.")
            self._review_armed = True

    def authorize_download(self):
        with self._lock:
            if (self._closed or self._served or self._download_armed
                    or (self._review_path is not None and not self._review_served)):
                raise ValueError("Exact single-use generated download response required.")
            self._download_armed = True

    def revoke(self):
        with self._lock:
            self._review_armed = False
            self._download_armed = False

    def _wait_for_release(self, remaining):
        """Only active waiting consumes the bounded generated response budget."""
        with self._condition:
            while not self._released and not self._closed:
                if self._paused:
                    self._condition.wait()
                    continue
                if remaining <= 0:
                    return False
                start = monotonic()
                self._condition.wait(remaining)
                remaining -= monotonic() - start
            return self._released and not self._closed

    def set_paused(self, paused):
        with self._condition:
            self._paused = paused
            self._condition.notify_all()

    def release(self):
        with self._condition:
            self._released = True
            self._condition.notify_all()

    def close(self):
        with self._lock:
            self._closed = True
            self._review_armed = False
            self._download_armed = False
        self.release()
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=2)
        self._server.server_close()


class _ExactUrlGuard(QWebEngineUrlRequestInterceptor):
    """Exact GET grants; visible transfers also require native main-frame link lineage."""
    def __init__(self, url, parent, *, review_url=None, origin=None, download_token=None):
        super().__init__(parent)
        self._url = bytes(url.toEncoded())
        self._review_url = None if review_url is None else bytes(review_url.toEncoded())
        self._origin = None if origin is None else bytes(origin.toEncoded())
        self._lock = Lock()
        self._grant = None
        self._download_token = None if download_token is None else download_token.encode("ascii")
        if (self._review_url is None) != (self._download_token is None):
            raise ValueError("Exact visible download grant capability required.")
        self._visible_link_granted = False

    @property
    def visible_link_granted(self):
        with self._lock:
            return self._visible_link_granted

    def arm(self):
        with self._lock:
            self._grant = "download"

    def arm_review(self):
        with self._lock:
            self._grant = "review"

    def disarm(self):
        with self._lock:
            self._grant = None

    def interceptRequest(self, info):
        url = bytes(info.requestUrl().toEncoded())
        method = bytes(info.requestMethod())
        with self._lock:
            grant = self._grant
            # Visible review page is a single main-frame load. No subresources,
            # reloads, popups, redirects, script requests or cross-origin requests.
            if grant == "review":
                allowed = (method == b"GET" and url == self._review_url
                           and info.resourceType() == QWebEngineUrlRequestInfo.ResourceType.ResourceTypeMainFrame
                           and bytes(info.firstPartyUrl().toEncoded()) == self._review_url)
            elif grant == "download":
                allowed = method == b"GET" and url == self._url
                if self._review_url is not None:
                    allowed = (allowed and info.resourceType() == QWebEngineUrlRequestInfo.ResourceType.ResourceTypeMainFrame
                               and info.navigationType() == QWebEngineUrlRequestInfo.NavigationType.NavigationTypeLink
                               and bytes(info.firstPartyUrl().toEncoded()) == self._review_url
                               and bytes(info.initiator().toEncoded()) == self._origin)
            else:
                allowed = False
            if allowed and self._review_url is not None:
                # Only one exact visible navigation can leave the profile.
                # The response itself requires this header, which a blocked
                # foreign programmatic download never receives.
                if grant == "download":
                    info.setHttpHeader(b"X-GAM-Generated-Grant", self._download_token)
                    self._visible_link_granted = True
                self._grant = None
        info.block(not allowed)


class _VisibleReviewPage(QWebEnginePage):
    """The only page allowed to authorize an explicit native visible link click."""
    def __init__(self, profile, owner):
        super().__init__(profile, profile)
        self._owner = owner
        for attribute in (QWebEngineSettings.WebAttribute.JavascriptEnabled,
                          QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows,
                          QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,
                          QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
                          QWebEngineSettings.WebAttribute.PluginsEnabled):
            self.settings().setAttribute(attribute, False)

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        return self._owner._accept_visible_navigation(url, navigation_type, is_main_frame)

    def createWindow(self, _window_type):
        return None


@dataclass(frozen=True)
class NativeFixtureStatus:
    phase: str
    native_request_id: int | None
    received_bytes: int
    reported_total_bytes: int | None
    file_sha256: str | None
    rejected_requests: int
    message: str
    rejected_navigations: int = 0
    paused: bool = False
    pause_pending: bool | None = None
    cancelling: bool = False


def _directory_identity(path):
    info = _ordinary_path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError("Exact ordinary generated download directory required.")
    return info.st_dev, info.st_ino


class FixtureQtDownload(QObject):
    """Own a real, single-use Qt download request for one prepared fixture.

    Native request callbacks are correlated by the exact page, profile signal,
    generated URL, native object and request ID. Only an exact journal start
    receipt permits accept(). Output stays in a private generated temp directory.
    Review closure does not destroy a running native request. Failed or uncertain
    operations are not silently retried, and completion requires the actual file.
    """
    changed = Signal()

    def __init__(self, controller, page, request, *, pending, catalog, artifact,
                 reservations, volumes, evidence, hold_response=False, report_total=True,
                 visible_review=False, recovery_queue=None, runtime_run=None, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only native fixture required.")
        if (type(controller) is not FixtureManagedReview or type(page) is not FixtureReviewPage
                or type(request) is not FixtureBrowserRequest or request.page is not page
                or type(artifact) is not GeneratedSourceArtifact
                or artifact.candidate_id != request.candidate_id
                or len(artifact.payload) != request.expected_bytes
                or type(hold_response) is not bool or type(report_total) is not bool
                or type(visible_review) is not bool):
            raise ValueError("Exact prepared generated review, request and artifact required.")
        if recovery_queue is not None:
            from .persistent_job_journal import PersistentJobJournal
            if type(recovery_queue) is not PersistentJobJournal or recovery_queue._reservations is not reservations:
                raise ValueError("Exact original native generated queue required.")
        scope = None if runtime_run is None else checked_run(runtime_run)
        if scope is not None:
            if recovery_queue is None:
                raise ValueError("Explicit runtime requires original generated recovery queue.")
            scope.require_directory(controller._journal.path.parent, "gam-decision-fixture-")
            scope.require_directory(reservations.store.fixture_root, "gam-manual-review-demo-")
        app = QApplication.instance()
        if not isinstance(app, QApplication) or QThread.currentThread() != app.thread():
            raise ValueError("Native fixture requires the Qt application owner thread.")
        super().__init__()
        self._runtime_run = scope
        self._controller = controller
        self._handle = page
        self._request_handle = request
        self._inputs = dict(pending=pending, catalog=catalog, artifact=artifact,
                            reservations=reservations, volumes=volumes, evidence=evidence)
        self._status = NativeFixtureStatus("prepared", None, 0, None, None, 0,
                                         "Explicit native fixture start required.")
        self._native = None
        self._bound = False
        self._accepted_native = False
        self._sequence = 0
        self._remaining_ms = None
        self._fatal = None
        self._queued = False
        self._disposed = False
        self._file_identity = None
        self._extraction_handoff = None
        self._download_ticket = None
        self._recovery_queue = recovery_queue
        self._visible = visible_review
        self._review_navigation_claimed = False
        self._authorized_link = False
        self._visible_view = None
        self._require_prepared()
        # No implicit recursive cleanup; retain unexpected or uncertain output.
        self._directory = (Path(mkdtemp(prefix="gam-native-browser-fixture-")).resolve(strict=True)
                           if self._runtime_run is None else
                           self._runtime_run.new_directory("gam-native-browser-fixture-"))
        self._directory_id = _directory_identity(self._directory)
        self._output = self._directory / _FILENAME
        details = (self._item().row.search.target.title, request.candidate_id, artifact.source_id) if visible_review else None
        self._response = _FixtureResponse(artifact.payload, hold=hold_response, report_total=report_total,
                                          review_details=details)
        self._profile = QWebEngineProfile(self)
        if not self._profile.isOffTheRecord():
            raise RuntimeError("Generated browser profile must be off the record.")
        self._guard = _ExactUrlGuard(self._response.url, self._profile,
                                    review_url=self._response.review_url, origin=self._response.origin,
                                    download_token=self._response._download_token)
        self._profile.setUrlRequestInterceptor(self._guard)
        self._page = _VisibleReviewPage(self._profile, self) if visible_review else QWebEnginePage(self._profile, self._profile)
        if visible_review:
            self._page.loadFinished.connect(self._visible_load_finished)
        self._profile.downloadRequested.connect(self._on_requested)
        self._watchdog = QTimer(self)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self._timeout)

    @property
    def status(self):
        return self._status

    def _owner(self):
        if self._disposed or QThread.currentThread() != self.thread():
            raise ValueError("Native fixture must be operated on its live Qt owner thread.")

    def _update(self, **changes):
        if changes.get("phase", self.status.phase) != "active":
            changes.update(paused=False, pause_pending=None, cancelling=False)
            self._remaining_ms = None
            self._response.set_paused(False)
        next_status = replace(self._status, **changes)
        if next_status != self._status:
            self._status = next_status
            self.changed.emit()

    def _item(self):
        row = next((item for item in self._controller.capture().rows
                    if item.row.flag.flag_id == self._handle.flag_id), None)
        if (row is None or row.row.store_id != self._handle.store_id
                or row.row.flag.session_id != self._handle.session_id
                or row.callback is None or row.callback.request is not self._request_handle
                or row.reconciliation_required):
            raise ValueError("Exact current local generated review receipt required.")
        return row

    def _require_prepared(self):
        if not self._item().can_start:
            raise ValueError("Exact prepared, open generated review required.")

    def _require_progress_revalidated(self):
        # Other native transfers can record bytes after explicit start and
        # before the asynchronous request receipt. Refresh only proved,
        # unrelated byte progress with identical candidate/plan/capacity.
        receipt = self._controller.revalidate_prepared_progress(
            self._handle, self._request_handle, **self._inputs, **_CONFIRM)
        if receipt.request is not self._request_handle or receipt.phase != "prepared" or receipt.reconciliation_required:
            raise ValueError("Exact prepared native request unavailable.")
        self._require_prepared()

    def _require_visible_prepared(self):
        if not self._visible:
            raise ValueError("Visible generated review required.")
        self._require_progress_revalidated()

    def _ordinary_target(self, *, absent=False):
        if self._runtime_run is not None:
            self._runtime_run.require_directory(self._directory, "gam-native-browser-fixture-")
        if _directory_identity(self._directory) != self._directory_id:
            raise ValueError("Generated download directory identity changed.")
        if absent and (self._output.exists() or self._output.is_symlink()):
            raise ValueError("Generated target already exists.")
        return self._output

    def start(self, *, confirmed=False):
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit native fixture start required.")
        if self._visible:
            raise ValueError("Visible review transfers must originate from their authorized browser link.")
        if self.status.phase != "prepared":
            raise ValueError("Native fixture start is single-use.")
        self._require_prepared()
        self._ordinary_target(absent=True)
        self._response.start()
        self._response.authorize_download()
        self._guard.arm()
        self._watchdog.start(40_000)
        self._update(phase="awaiting_request", message="Awaiting exact native browser request.")
        # Qt emits downloadRequested; no accept() or durable binding here.
        if self.status.phase == "awaiting_request":
            try:
                self._page.download(self._response.url, _FILENAME)
            except RuntimeError as exc:
                self._guard.disarm()
                self._response.revoke()
                self._watchdog.stop()
                self._response.release()
                self._update(phase="refused", message=f"Native request could not launch: {exc}")
                raise

    def attach_visible_view(self, view, *, confirmed=False):
        """Attach one exact Qt view to this review page, never a caller-supplied URL."""
        from PySide6.QtWebEngineWidgets import QWebEngineView
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit generated review view required.")
        if (not self._visible or self.status.phase != "prepared"
                or type(view) is not QWebEngineView or self._visible_view is not None):
            raise ValueError("Exact single generated review view required.")
        view.setPage(self._page)
        view.destroyed.connect(self._view_destroyed)
        self._visible_view = view

    def _view_destroyed(self, *_):
        # Destruction cannot authorize a request. A normal window performs
        # exact durable review closure first; unexpected destruction revokes.
        self._visible_view = None
        if not self._disposed and self.status.phase in ("review_loading", "review_ready", "awaiting_request"):
            self._guard.disarm()
            self._response.revoke()
            self._watchdog.stop()
            self._response.release()
            self._update(phase="refused", message="Visible review disappeared before native acceptance.")
        elif self._runtime_run is not None and not self._disposed:
            # Closing a terminal visible view may free a scoped admission
            # slot even when there is no status transition.
            self.changed.emit()

    def open_visible_review(self, *, confirmed=False):
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit visible generated review opening required.")
        if not self._visible or self._visible_view is None or self.status.phase != "prepared":
            raise ValueError("Exactly one attached visible generated review required.")
        self._require_visible_prepared()
        self._ordinary_target(absent=True)
        self._response.start()
        self._response.authorize_review()
        self._guard.arm_review()
        self._watchdog.start(12_000)
        self._update(phase="review_loading", message="Loading isolated generated review page; no download authorized.")
        if self.status.phase == "review_loading":
            self._page.load(self._response.review_url)

    def _visible_load_finished(self, ok):
        if self._disposed or self.status.phase != "review_loading":
            return
        self._watchdog.stop()
        self._guard.disarm()
        try:
            if (not ok or not self._response.review_served
                    or not self._review_navigation_claimed or self._page.url() != self._response.review_url):
                raise ValueError("Exact generated review page did not load.")
            self._require_visible_prepared()
        except Exception as exc:
            self._response.revoke()
            self._update(phase="refused", message=f"Visible review refused: {exc}")
        else:
            self._update(phase="review_ready", message="Inspect this candidate; click its link to authorize the generated download.")

    def _accept_visible_navigation(self, url, navigation_type, is_main_frame):
        nav = QWebEnginePage.NavigationType
        if self._disposed or not self._visible:
            return False
        if (self.status.phase == "review_loading" and is_main_frame
                and not self._review_navigation_claimed and url == self._response.review_url
                and navigation_type in (nav.NavigationTypeTyped, nav.NavigationTypeOther)):
            self._review_navigation_claimed = True
            return True
        if (self.status.phase == "review_ready" and is_main_frame
                and navigation_type == nav.NavigationTypeLinkClicked and url == self._response.url
                and self._page.url() == self._response.review_url and self._response.review_served
                and self._visible_view is not None and self._visible_view.isVisible()
                and not self._authorized_link):
            try:
                self._require_visible_prepared()
                self._ordinary_target(absent=True)
                self._response.authorize_download()
            except Exception as exc:
                self._guard.disarm()
                self._response.revoke()
                self._update(phase="reconciliation_required", message=f"Visible candidate authorization refused: {exc}")
                return False
            self._authorized_link = True
            self._guard.arm()
            self._watchdog.start(40_000)
            self._update(phase="awaiting_request", message="Exact visible link authorized; awaiting native request receipt.")
            return self.status.phase == "awaiting_request"
        self._update(rejected_navigations=self.status.rejected_navigations + 1)
        return False

    @staticmethod
    def _reported(native):
        received, total = native.receivedBytes(), native.totalBytes()
        # QtWebEngine 6.12 reports 0 for an unknown-length HTTP response
        # (and may report negative totals). Empty generated archives are
        # prohibited, so neither is evidence of a known nonzero byte total.
        return received, None if total <= 0 else total

    def _valid_report(self, received, total):
        expected = self._request_handle.expected_bytes
        return (type(received) is int and self.status.received_bytes <= received <= expected
                and (total is None or type(total) is int and total == expected)
                and (self.status.reported_total_bytes is None or total == self.status.reported_total_bytes))

    def _on_requested(self, native):
        # Profile signal is connected exclusively to this owner's private profile.
        if native is self._native:
            return  # Duplicate observation of the already-owned native object.
        same_url, blocked_visible_foreign = True, False
        try:
            same_url = native.url() == self._response.url
            same_page = native.page() is self._page
            request_pending = (native.state() == _STATE.DownloadRequested
                               and not native.isSavePageDownload() and not native.isFinished())
            # Qt may emit a DownloadRequested signal even for an intercepted
            # blocked programmatic request (empty MIME, zero bytes/total).
            # It can arrive *after* the real authorized link reached HTTP.
            # The visible response requires the exact interceptor's capability;
            # a foreign empty notification is cancelled without consuming or
            # revoking that already-proved link. Positive/ambiguous evidence
            # or a wrong same-page request still fails closed.
            blocked_visible_foreign = (
                self._visible and self._authorized_link and self._guard.visible_link_granted
                and type(native) is QWebEngineDownloadRequest
                and same_url and not same_page and request_pending
                and native.mimeType() == "" and native.receivedBytes() == 0 and native.totalBytes() <= 0)
            match = (self.status.phase == "awaiting_request" and type(native) is QWebEngineDownloadRequest
                     and same_page and self._page.profile() is self._profile
                     and self._profile.isOffTheRecord() and same_url and request_pending
                     and self._response.served
                     and (not self._visible or (self._authorized_link and self._guard.visible_link_granted
                                                and native.mimeType() == "application/zip")))
            received, total = self._reported(native) if match else (-1, None)
            match = match and received == 0 and self._valid_report(received, total)
        except (RuntimeError, ValueError):
            match, blocked_visible_foreign = False, False
        if not match:
            changes = dict(rejected_requests=self.status.rejected_requests + 1)
            # Preserve the refusal for an ambiguous or genuinely foreign
            # consumed response, especially legacy nonvisible downloads.
            if (self.status.phase == "awaiting_request" and self._response.served
                    and same_url and not blocked_visible_foreign):
                self._guard.disarm()
                self._response.revoke()
                self._watchdog.stop()
                self._response.release()
                changes.update(phase="refused", message="Native request identity or initial evidence did not match.")
            self._update(**changes)
            native.cancel()
            return
        self._guard.disarm()  # No further request, redirect, retry or navigation allowed.
        self._response.revoke()
        self._native = native
        if self._runtime_run is not None:
            # Binding may refuse before normal observation connections are
            # installed. Only actual native finish can free the slot.
            native.isFinishedChanged.connect(self._scoped_lifetime_changed)
        # Do not emit a UI callback between identifying the native object and
        # making the single reviewed binding/accept decision.
        self._status = replace(self._status, native_request_id=native.id())
        try:
            self._require_progress_revalidated()
            self._ordinary_target(absent=True)
            native.setDownloadDirectory(str(self._directory))
            native.setDownloadFileName(_FILENAME)
            if (Path(native.downloadDirectory()) != self._directory
                    or native.downloadFileName() != _FILENAME):
                raise ValueError("Native target differs from private generated target.")
            receipt = self._controller.start_request(self._handle, self._request_handle,
                                                     **self._inputs, **_CONFIRM)
            if receipt.request is not self._request_handle or receipt.phase != "started":
                raise ValueError("Exact durable native start receipt unavailable.")
            self._bound = True
            # The exact durable stream and output directory must survive a
            # restart before the native browser is allowed to write.
            self._download_ticket = seal_native_download(
                self._controller._journal, self._item().row.flag,
                self._directory, self._directory_id, queue=self._recovery_queue, **_DEV, **(
                    {} if self._runtime_run is None else {"runtime_run": self._runtime_run}))
        except Exception as exc:
            # A start response can be lost after commit. Never accept or adopt
            # possibly committed transfer evidence; leave it for reconciliation.
            self._watchdog.stop()
            try:
                uncertain = self._item().callback.phase != "prepared"
            except Exception:
                uncertain = True
            self._update(phase="reconciliation_required" if uncertain else "refused",
                         message=f"Native request not accepted: {exc}")
            native.cancel()
            self._response.release()
            return
        native.receivedBytesChanged.connect(self._schedule_observe)
        native.totalBytesChanged.connect(self._schedule_observe)
        native.stateChanged.connect(self._schedule_observe)
        native.isFinishedChanged.connect(self._schedule_observe)
        native.isPausedChanged.connect(self._schedule_observe)
        try:
            native.accept()
            self._accepted_native = True
        except Exception as exc:
            self._fatal = f"Native accept failed: {exc}"
            native.cancel()
        self._update(phase="active", message="Exact generated browser transfer bound to native request.")
        self._schedule_observe()

    def _scoped_lifetime_changed(self, *_):
        # Defer until the native signal/transaction has returned.
        if not self._disposed:
            QTimer.singleShot(0, self._notify_scoped_lifetime)

    def _notify_scoped_lifetime(self):
        if not self._disposed:
            self.changed.emit()

    def _schedule_observe(self, *_):
        if not self._queued and not self._disposed:
            self._queued = True
            QTimer.singleShot(0, self._observe)

    def _record(self, action, received=None, total=None):
        if self._runtime_run is not None:
            self._ordinary_target()
        callback = FixtureBrowserCallback(self._sequence + 1, action, received, total)
        result = self._controller.deliver(self._handle, self._request_handle, callback)
        if (result.request is not self._request_handle or result.last_sequence != callback.sequence
                or result.last_action != action or result.reconciliation_required):
            raise ValueError("Exact callback receipt unavailable.")
        self._sequence = callback.sequence

    def _failed_observation(self, exc):
        self._watchdog.stop()
        self._update(phase="reconciliation_required",
                     message=f"Native callback could not be reconciled: {exc}")
        if self._native is not None and not self._native.isFinished():
            self._native.cancel()
        self._response.release()

    def _observe(self):
        self._queued = False
        if self._disposed or self.status.phase != "active":
            return
        native = self._native
        try:
            if self._runtime_run is not None:
                self._ordinary_target()
            if (not self._bound or native is None or native.id() != self.status.native_request_id
                    or native.page() is not self._page or native.url() != self._response.url):
                raise ValueError("Registered native request identity changed.")
            state = native.state()
            if state in (_STATE.DownloadCancelled, _STATE.DownloadInterrupted, _STATE.DownloadCompleted):
                if not native.isFinished():
                    if state == _STATE.DownloadInterrupted:
                        self._fatal = "Native generated response interrupted; resume is disabled."
                        native.cancel()
                        self._response.release()
                    return  # Wait for isFinishedChanged; never infer stopped writes.
                self._watchdog.stop()
                if state == _STATE.DownloadCompleted and self._fatal is None:
                    received, total = self._reported(native)
                    if (not self._valid_report(received, total) or received != self._request_handle.expected_bytes
                            or Path(native.downloadDirectory()) != self._directory
                            or native.downloadFileName() != _FILENAME):
                        self._fatal = "Completed native byte/path evidence differs from plan."
                    else:
                        try:
                            identity, data = _read_regular(self._ordinary_target(), self._request_handle.expected_bytes)
                            if data != self._inputs["artifact"].payload:
                                raise ValueError("Completed file differs from generated artifact.")
                            digest = sha256(data).hexdigest()
                        except (ValueError, OSError) as exc:
                            self._fatal = str(exc)
                        else:
                            self._record("complete", received, total)
                            self._file_identity = identity
                            self._update(phase="completed", received_bytes=received, reported_total_bytes=total,
                                         file_sha256=digest, message="Native file matched; explicit verification required.")
                            return
                action = "cancel" if state == _STATE.DownloadCancelled and self._fatal is None else "fail"
                self._record(action)
                self._update(phase="cancelled" if action == "cancel" else "failed",
                             message=self._fatal or f"Native request ended: {state.name}.")
                self._response.release()
                return
            if state != _STATE.DownloadInProgress:
                return
            received, total = self._reported(native)
            if not self._valid_report(received, total):
                self._fatal = "Native progress conflicts with reviewed generated byte bounds."
                native.cancel()
                self._response.release()
                return
            self._observe_pause(native)
            if (received, total) != (self.status.received_bytes, self.status.reported_total_bytes):
                self._record("progress", received, total)
                self._update(received_bytes=received, reported_total_bytes=total)
        except Exception as exc:
            self._failed_observation(exc)

    def _timeout(self):
        if self.status.phase == "review_loading":
            self._guard.disarm()
            self._response.revoke()
            self._update(phase="refused", message="Exact generated review document did not load before its deadline.")
        elif self.status.phase == "awaiting_request":
            self._guard.disarm()
            self._response.revoke()
            self._response.release()
            self._update(phase="refused", message="Exact native browser request did not arrive.")
        elif self.status.phase == "active":
            self._fatal = "Native generated transfer exceeded its bounded deadline."
            self._native.cancel()
            self._response.release()
            QTimer.singleShot(1000, lambda: self._failed_observation(self._fatal)
                              if self.status.phase == "active" else None)

    def _restart_deadline(self):
        if self._remaining_ms is not None:
            self._watchdog.start(self._remaining_ms)
            self._remaining_ms = None

    def _observe_pause(self, native):
        # Record only actual Qt state. A button click or the existence of a
        # journal progress row cannot establish a live pause.
        paused = native.isPaused()
        if self.status.cancelling or self._fatal is not None:
            return
        if paused == self.status.paused:
            return
        if paused:
            remaining = self._watchdog.remainingTime()
            if remaining <= 0:
                raise ValueError("No live transfer deadline remains.")
            self._remaining_ms = remaining
            self._watchdog.stop()
        else:
            self._restart_deadline()
        self._response.set_paused(paused)
        self._update(paused=paused, pause_pending=None,
                     message=("Download paused. Resume this request or cancel it."
                              if paused else "Download resumed on the original request."))

    def _pause_control(self, paused, confirmed):
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit transfer control confirmation required.")
        native = self._native
        if (self.status.phase != "active" or self.status.cancelling or self._fatal is not None
                or self.status.pause_pending is not None or self.status.paused == paused
                or not self._bound or not self._accepted_native or native is None
                or native.isFinished() or native.state() != _STATE.DownloadInProgress
                or native.isPaused() != self.status.paused or native.id() != self.status.native_request_id
                or native.page() is not self._page or native.url() != self._response.url
                or self._page.profile() is not self._profile or not self._profile.isOffTheRecord()
                or Path(native.downloadDirectory()) != self._directory or native.downloadFileName() != _FILENAME
                or self._item().callback.phase != "started" or not self._valid_report(*self._reported(native))):
            raise ValueError("Exact active native request and a new pause state required.")
        self._ordinary_target(absent=True)
        # A consumed response is never opened again. Resume is only for a
        # paused, still-active native object, never a terminal interruption.
        if not paused:
            self._restart_deadline()
        self._status = replace(self._status, pause_pending=paused)
        try:
            (native.pause if paused else native.resume)()
        except Exception:
            self._status = replace(self._status, pause_pending=None)
            self._schedule_observe()
            raise
        self.changed.emit()
        self._schedule_observe()

    def pause(self, *, confirmed=False):
        self._pause_control(True, confirmed)

    def resume(self, *, confirmed=False):
        self._pause_control(False, confirmed)

    def release_response(self, *, confirmed=False):
        self._owner()
        if (confirmed is not True or self.status.phase != "active" or self.status.cancelling
                or self.status.paused or self.status.pause_pending is not None or self._native.isPaused()):
            raise ValueError("Explicit active unpaused generated response release required.")
        if self._runtime_run is not None:
            self._ordinary_target()
        self._response.release()

    def cancel(self, *, confirmed=False):
        self._owner()
        if confirmed is not True or self.status.phase != "active":
            raise ValueError("Explicit active native cancellation required.")
        if self.status.cancelling:
            return
        self._restart_deadline()
        self._status = replace(self.status, cancelling=True, pause_pending=None)
        self._native.cancel()
        self._response.release()
        self.changed.emit()
        self._schedule_observe()

    @property
    def review_open(self):
        """Read whether this exact original review is still open, never adopt another."""
        self._owner()
        item = next((row for row in self._controller.capture().rows
                     if row.row.flag.flag_id == self._handle.flag_id), None)
        return (item is not None and item.row.store_id == self._handle.store_id
                and item.row.flag.session_id == self._handle.session_id and item.row.flag.session_open)

    def close_review(self, *, confirmed=False):
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit native review closure required.")
        if self._runtime_run is not None:
            self._ordinary_target()
        item = next((row for row in self._controller.capture().rows
                     if row.row.flag.flag_id == self._handle.flag_id), None)
        if (item is None or item.row.store_id != self._handle.store_id
                or item.row.flag.session_id != self._handle.session_id or not item.can_close):
            raise ValueError("Exact still-open generated review required.")
        # The journal can close an exact session even if its start receipt is
        # uncertain; do not infer either success or failure of its transfer.
        changed = self._controller.close_page(self._handle, **_CONFIRM)
        if changed.flag.transfer is None:
            self._watchdog.stop()
            self._guard.disarm()
            self._response.revoke()
            self._response.release()
            self._update(phase="deferred", message="Review deferred before native acceptance.")
        # If bound, retain the profile/page until the exact request is finished.
        return changed

    def _read_completed(self):
        self._owner()
        if self.status.phase != "completed" or self._file_identity is None:
            raise ValueError("Exact completed native file evidence required.")
        try:
            identity, data = _read_regular(self._ordinary_target(), self._request_handle.expected_bytes,
                                          self._file_identity)
            expected = self._inputs["artifact"]
            if (identity != self._file_identity or data != expected.payload
                    or sha256(data).hexdigest() != self.status.file_sha256):
                raise ValueError("Native generated file changed before verification.")
        except (ValueError, OSError) as exc:
            self._update(phase="reconciliation_required", message=f"Native file verification refused: {exc}")
            raise
        return GeneratedSourceArtifact(expected.source_id, expected.source_revision,
                                       expected.candidate_id, data)

    def recheck_completed_file(self):
        """Re-read exact generated output before a later handoff; no journal write."""
        return sha256(self._read_completed().payload).hexdigest()

    def verify(self, *, confirmed=False):
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit native generated verification required.")
        item = self._item()
        artifact = self._read_completed()
        selection = item.row.search.selection
        reviewed = review_fixture_source(self._inputs["pending"], selection.request, selection.policy,
                                         self._inputs["catalog"], **_DEV)
        return self._controller.verify_completion(item, reviewed, self._inputs["pending"],
            self._inputs["catalog"], artifact, expected_sha256=self.status.file_sha256,
            writes_stopped=True, **_CONFIRM)

    def capture_extraction_handoff(self, journal, *, confirmed=False):
        """Issue exact stopped native source evidence; no reservation or extraction."""
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit generated native handoff review required.")
        from .native_extraction_source import NativeFixtureExtractionHandoff
        return NativeFixtureExtractionHandoff.capture(self, journal, **_DEV)

    @property
    def can_dispose(self):
        return (not self._disposed and self._visible_view is None
                and self.status.phase not in ("awaiting_request", "active", "review_loading", "review_ready")
                and (self._native is None or self._native.isFinished()))

    def dispose(self, *, confirmed=False):
        """Explicitly release only the generated resources after native I/O stops."""
        self._owner()
        if confirmed is not True:
            raise PermissionError("Explicit generated native cleanup required.")
        if not self.can_dispose:
            raise ValueError("Native request may still be writing; retain generated resources.")
        self._disposed = True
        self._watchdog.stop()
        self._guard.disarm()
        self._response.close()
        self._profile.downloadRequested.disconnect(self._on_requested)
        self._profile.setUrlRequestInterceptor(None)
        # Explicit deletion order: page first, profile afterwards.
        self._page.deleteLater()
        self._profile.deleteLater()
        # Preserve uncertain and unexpected generated files. Never recursively
        # remove a directory or follow a link, nor clean a substituted output.
        if (self._download_ticket is not None or self._bound
                or self.status.phase in ("completed", "reconciliation_required")
                or self._extraction_handoff is not None):
            return self._directory
        try:
            self._ordinary_target()
            entries = tuple(self._directory.iterdir())
            if entries and not self._accepted_native:
                return self._directory
            for entry in entries:
                info = _ordinary_path(entry).lstat()
                if (entry.name not in (_FILENAME, _FILENAME + ".crdownload")
                        or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (entry == self._output and self._file_identity is not None
                            and (info.st_dev, info.st_ino) != self._file_identity)):
                    return self._directory
            for entry in entries:
                entry.unlink()
            self._directory.rmdir()
        except (OSError, ValueError):
            return self._directory
        return None
