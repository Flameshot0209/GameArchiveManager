"""Explicit application-owned Standard/Portable workspace qualification.

This entry point never opens the legacy project library or an external source
spreadsheet implicitly. Release promotion and source profile activation are
separate from qualification.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .core.application_layout import ApplicationLayout
from .library.application_profiles import read_application_profile, offline_profile
from .library.acquisition_session import AcquisitionSession
from .library.database import LibraryDatabase
from .library.digital import DigitalArchive
from .library.physical import PhysicalCollection
from .library.grid_adapter import LibraryGridAdapter
from .library.pipeline_archive import _check_path


def initialize_library(layout):
    """Create a fresh owned database only; do not silently migrate an existing one."""
    path = layout.library_database()
    if not path.exists():
        with path.open("xb"):
            pass
        LibraryDatabase(path).initialize()
        DigitalArchive(path).initialize()
        PhysicalCollection(path).initialize()
    else:
        _check_path(path, file=True)
    LibraryGridAdapter(path).load()
    DigitalArchive(path).list_verified()
    return path


def open_session(layout, *, automatic_artwork=False):
    initialize_library(layout)
    try:
        parameters = read_application_profile(layout)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        session = AcquisitionSession(layout=layout, **offline_profile())
        session.profile_issue = f"Source profile needs review: {exc}"
        return session
    if not automatic_artwork:
        parameters['auto_artwork'] = False
    session = AcquisitionSession(layout=layout, **parameters)
    # Pause applies to this running session; the normal launch resumes the
    # independent automatic artwork queue, not acquisition downloads.
    if session.auto_artwork and "artwork" in session.artwork_pipeline.paused_stages():
        try:
            session.artwork_pipeline.set_stage_paused("artwork", False)
        except (OSError, ValueError, RuntimeError) as exc:
            session.profile_issue = f"Could not resume artwork automatically: {exc}"
    return session


def main(argv=None, *, native_launcher=None, ready_callback=None, package_manifest=None):
    parser = argparse.ArgumentParser(description=__doc__)
    locations = parser.add_mutually_exclusive_group(required=True)
    locations.add_argument("--portable-root", type=Path)
    locations.add_argument("--standard-data", type=Path)
    parser.add_argument("--qualification", action="store_true", required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)
    from PySide6.QtWidgets import QApplication
    from . import __version__
    from .app import MainWindow
    from .startup import application_icon, configure_windows_identity, apply_windows_taskbar_identity, start_application_update_check
    configure_windows_identity()
    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setApplicationName("Game Archive Manager")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(application_icon())
    from .core.portable_bootstrap import package_use_lock
    parent = args.portable_root if args.portable_root is not None else args.standard_data
    creation_requests = []
    sync_requests = []
    with package_use_lock(parent, state=True):
        from .core.library_sync import recover_pending_sync
        recovered = recover_pending_sync(parent, "portable" if args.portable_root is not None else "standard")
        result = _open_locked(app, args, native_launcher, ready_callback, package_manifest,
                              creation_requests=creation_requests, sync_requests=sync_requests,
                              sync_recovered=recovered)
    if result == 0 and sync_requests:
        from .library_sync_ui import run_library_sync
        run_library_sync(sync_requests[0], parent)
    elif result == 0 and creation_requests:
        from .portable_creation import run_portable_creation
        run_portable_creation(creation_requests[0], parent,
            runtime_root=Path(native_launcher).parent if native_launcher is not None else None)
    return result


def _open_locked(app, args, native_launcher, ready_callback, package_manifest, *, creation_requests=None, sync_requests=None, sync_recovered=False):
    from .app import MainWindow
    from .startup import apply_windows_taskbar_identity, start_application_update_check
    layout = (ApplicationLayout.portable(args.portable_root, create=True)
              if args.portable_root is not None
              else ApplicationLayout.standard(args.standard_data, create=True))
    session = open_session(layout, automatic_artwork=not args.smoke)
    try:
        window = MainWindow(application_acquisition_session=session)
        if native_launcher is not None:
            apply_windows_taskbar_identity(window, native_launcher)
        window.show()
        if sync_recovered:
            window.statusBar().showMessage("Interrupted library retrieval rolled back; original library restored.")
        if not args.smoke and ready_callback is not None:
            ready_callback()
        if not args.smoke and native_launcher is not None:
            print("GAM-READY", flush=True)
        if args.smoke:
            app.processEvents()
            assert window.application_library_view.connected_panel.library_path == layout.library_database()
            window.close()
            app.processEvents()
            return 0
        downloader = None
        if native_launcher is not None and package_manifest is not None:
            from .update_download import UpdateDownload
            downloader = UpdateDownload(window, Path(native_launcher).parent, layout.mode)
        def record_update(result, checker):
            # Small, current, application-owned diagnostic; no tokens, URLs
            # or user data. Failure to write must never prevent offline startup.
            import json, os
            from datetime import datetime, timezone
            from uuid import uuid4
            from .core.portable_bootstrap import check_path
            temporary = None
            try:
                directory = check_path(layout.directory("logs"))
                target = directory / "update-check.json"
                if target.exists() or target.is_symlink():
                    check_path(target, file=True)
                temporary = directory / (".update-check-" + uuid4().hex + ".tmp")
                with temporary.open("x", encoding="utf8") as stream:
                    json.dump({"checked_at": datetime.now(timezone.utc).isoformat(),
                               "edition": layout.mode, "status": result.status,
                               "offered_version": result.version,
                               "detail": getattr(result, "detail", ""),
                               "attempts": getattr(checker, "attempts", 0)}, stream)
                os.replace(temporary, target)
            except (OSError, ValueError):
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
        update_checker = start_application_update_check(window, edition=layout.mode,
                            install_callback=downloader.begin if downloader is not None else None,
                            result_callback=record_update)
        try:
            result = app.exec()
        finally:
            update_checker.cancel()
    finally:
        session.close()
    if result == 0 and window.library_sync_request is not None and sync_requests is not None:
        sync_requests.append(window.library_sync_request)
        return result  # Do not start an updater concurrently with library synchronization.
    if result == 0 and layout.mode == "standard" and window.portable_creation_request is not None and creation_requests is not None:
        creation_requests.append(window.portable_creation_request)
        # A simultaneous staged update remains available for a later startup;
        # do not launch maintenance concurrently with Portable creation.
        return result
    if downloader is not None and downloader.payload is not None and result == 0:
        from .core.maintenance_worker import launch_update
        root = Path(native_launcher).parent
        launch_update(root, root / "app/site", downloader.payload, edition=layout.mode,
                      manifest_sha=package_manifest)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
