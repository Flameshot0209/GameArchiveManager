"""Standalone, standard-library-only Portable qualification launcher.

The embedded interpreter invokes a copy of this file directly with -I -S -B.
Relative content inventory detects accidental damage and remains valid after
a closed copy to another drive. This is integrity verification, not a release
signature or trust in an arbitrary modified launcher.
"""
from __future__ import annotations

import argparse
import ast
from email.parser import BytesParser
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from time import monotonic

_MAX_MEMBERS = 50000
_MAX_BYTES = 3 * 1024**3
_MAX_FILE = 1024**3
_MANIFEST = "portable-manifest.json"
_HEX = re.compile(r"[0-9a-f]{64}")


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _checked_stat(path, *, file=False):
    path = Path(path).absolute()
    info = path.lstat()
    for node in (path, *path.parents):
        current = info if node == path else node.lstat()
        if (stat.S_ISLNK(current.st_mode) or getattr(current, "st_file_attributes", 0) & 0x400):
            raise ValueError("Portable package cannot traverse linked paths")
    if file:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_FILE:
            raise ValueError("Portable file is not ordinary or exceeds its size bound")
    elif not stat.S_ISDIR(info.st_mode):
        raise ValueError("Portable directory is not ordinary")
    return path, info


def check_path(path, *, file=False):
    return _checked_stat(path, file=file)[0]


@contextmanager
def package_use_lock(root, *, state=False):
    """Hold one exclusive package lease through verification and application use.

    The permanent empty lock inode is never deleted or replaced. OS locks are
    released when a process exits, including an unexpected interruption.
    """
    root = check_path(root)
    path = root / ("GAM-state-use.lock" if state else "GAM-use.lock")
    try:
        stream = path.open("x+b", buffering=0)
    except FileExistsError:
        check_path(path, file=True)
        stream = path.open("r+b", buffering=0)
    with stream:
        _, observed = _checked_stat(path, file=True)
        opened = os.fstat(stream.fileno())
        if ((opened.st_dev, opened.st_ino) != (observed.st_dev, observed.st_ino)
                or opened.st_size != 0 or opened.st_nlink != 1):
            raise ValueError("Unexpected package use lock identity or contents")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("GAM is already running or undergoing maintenance") from exc
        # Closing the original handle releases the OS-owned lock.
        yield


def inventory(root, *, progress=None):
    root, observed = _checked_stat(root)
    rows = []
    total = 0
    last_report = 0.0

    def report(*, force=False):
        nonlocal last_report
        now = monotonic()
        if progress is not None and (force or now - last_report >= 0.25):
            progress(len(rows), total)
            last_report = now

    report(force=True)
    def on_error(error):
        raise error
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=on_error):
        parent, parent_info = _checked_stat(directory)
        if parent_info.st_dev != observed.st_dev:
            raise ValueError("Portable package crosses another mounted device")
        for name in sorted(dirs):
            child = check_path(parent / name)
            rows.append([child.relative_to(root).as_posix(), "directory"])
        for name in sorted(files):
            child, before = _checked_stat(parent / name, file=True)
            if before.st_dev != observed.st_dev:
                raise ValueError("Portable file crosses another mounted device")
            digest = sha256()
            count = 0
            with child.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if ((opened.st_dev, opened.st_ino, opened.st_size) !=
                        (before.st_dev, before.st_ino, before.st_size)
                        or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode)):
                    raise ValueError("Portable file identity changed before verification")
                while block := stream.read(1024 * 1024):
                    count += len(block)
                    if count > before.st_size:
                        raise ValueError("Portable package file grew during verification")
                    digest.update(block)
                opened_after = os.fstat(stream.fileno())
                if ((opened_after.st_dev, opened_after.st_ino, opened_after.st_size, opened_after.st_mtime_ns)
                        != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)):
                    raise ValueError("Portable file changed during verification")
            after = child.lstat()
            if (count != before.st_size or after.st_nlink != 1
                    or not stat.S_ISREG(after.st_mode)
                    or getattr(after, "st_file_attributes", 0) & 0x400
                    or (before.st_dev, before.st_size, before.st_mtime_ns, before.st_ino)
                    != (after.st_dev, after.st_size, after.st_mtime_ns, after.st_ino)):
                raise ValueError("Portable package file changed during verification")
            total += count
            rows.append([child.relative_to(root).as_posix(), count, digest.hexdigest()])
            report()
            if len(rows) > _MAX_MEMBERS or total > _MAX_BYTES:
                raise ValueError("Portable package exceeds inventory bounds")
        if len(rows) > _MAX_MEMBERS:
            raise ValueError("Portable package exceeds entry count")
    final_root = _checked_stat(root)[1]
    if (final_root.st_dev, final_root.st_ino) != (observed.st_dev, observed.st_ino):
        raise ValueError("Portable package directory changed")
    rows.sort(key=lambda row: row[0])
    if not rows or len({row[0].casefold() for row in rows}) != len(rows):
        raise ValueError("Empty or ambiguous portable package inventory")
    report(force=True)
    return {"entries": len(rows), "bytes": total, "sha256": sha256(canonical(rows)).hexdigest()}


_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def runtime_version(site):
    """Read the sealed wheel identity without importing or executing its code."""
    site = check_path(site)
    version_file = check_path(site / "game_archive_manager" / "__init__.py", file=True)
    if version_file.stat().st_size > 65536:
        raise ValueError("Runtime version declaration exceeds bounds")
    try:
        nodes = ast.parse(version_file.read_text(encoding="utf-8")).body
        if nodes and isinstance(nodes[0], ast.Expr) and isinstance(nodes[0].value, ast.Constant) and isinstance(nodes[0].value.value, str):
            nodes = nodes[1:]
        if (len(nodes) != 1 or not isinstance(nodes[0], ast.Assign)
                or len(nodes[0].targets) != 1 or not isinstance(nodes[0].targets[0], ast.Name)
                or nodes[0].targets[0].id != "__version__" or not isinstance(nodes[0].value, ast.Constant)
                or type(nodes[0].value.value) is not str or not _VERSION.fullmatch(nodes[0].value.value)):
            raise ValueError("Expected a literal stable runtime version declaration")
        version = nodes[0].value.value
    except (SyntaxError, UnicodeError) as exc:
        raise ValueError("Invalid runtime version declaration") from exc
    distributions = [p for p in site.iterdir()
                     if re.fullmatch(r"(?i)game[-_]archive[-_]manager-.*\.dist-info", p.name)]
    if len(distributions) != 1 or distributions[0].name != f"game_archive_manager-{version}.dist-info":
        raise ValueError("Runtime version and wheel directory do not match")
    metadata = check_path(distributions[0] / "METADATA", file=True)
    if metadata.stat().st_size > 65536:
        raise ValueError("Runtime wheel metadata exceeds bounds")
    headers = BytesParser().parsebytes(metadata.read_bytes(), headersonly=True)
    if (headers.get_all("Name") != ["game-archive-manager"]
            or headers.get_all("Version") != [version]):
        raise ValueError("Runtime version and wheel metadata do not match")
    return version


def verify_payload(root, manifest_sha, *, progress=None, expected_edition=None, expected_version=None):
    root = check_path(root)
    if not isinstance(manifest_sha, str) or not _HEX.fullmatch(manifest_sha):
        raise ValueError("Expected independently recorded manifest digest")
    path = check_path(root / _MANIFEST, file=True)
    if path.stat().st_size > 65536:
        raise ValueError("Portable manifest exceeds size bound")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != manifest_sha:
        raise ValueError("Portable manifest differs from the qualification receipt")
    data = json.loads(raw.decode("ascii"))
    common = {"format", "source_sha", "site", "python"}
    if (type(data) is not dict or type(data.get("format")) is not int
            or data["format"] not in (1, 2)
            or set(data) != (common if data["format"] == 1 else common | {"edition", "version"})
            or canonical(data) != raw or not isinstance(data["source_sha"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", data["source_sha"])):
        raise ValueError("Portable manifest format mismatch")
    if expected_edition is not None and expected_edition not in ("portable", "standard"):
        raise ValueError("Unknown expected package edition")
    if data["format"] == 2:
        if (data["edition"] not in ("portable", "standard")
                or type(data["version"]) is not str or not _VERSION.fullmatch(data["version"])):
            raise ValueError("Package release identity is invalid")
        if expected_edition is not None and data["edition"] != expected_edition:
            raise ValueError("Package edition differs from the requested edition")
        if expected_version is not None and data["version"] != expected_version:
            raise ValueError("Package version differs from the signed release")
    elif expected_version is not None:
        # Legacy packages can still open and roll back. They cannot be a new
        # authenticated release candidate without a sealed release identity.
        raise ValueError("Signed update candidate requires a versioned edition manifest")
    for name in ("site", "python"):
        expected = data[name]
        if (type(expected) is not dict or set(expected) != {"entries", "bytes", "sha256"}
                or type(expected["entries"]) is not int or not 0 < expected["entries"] <= _MAX_MEMBERS
                or type(expected["bytes"]) is not int or not 0 <= expected["bytes"] <= _MAX_BYTES
                or not isinstance(expected["sha256"], str) or not _HEX.fullmatch(expected["sha256"])):
            raise ValueError("Portable manifest inventory bounds mismatch")
        callback = None if progress is None else lambda n, b: progress(name, n, expected["entries"], b, expected["bytes"])
        if inventory(root / "app" / name, progress=callback) != expected:
            raise ValueError(f"Portable {name} differs from sealed content")
    site = root / "app" / "site"
    if data["format"] == 2 and runtime_version(site) != data["version"]:
        raise ValueError("Sealed package version differs from its runtime")
    executable = check_path(root / "app" / "python" / "python.exe", file=True)
    return executable, site


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest-sha", required=True)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--standard-data", type=Path)
    parser.add_argument("--standard-install", type=Path)
    parser.add_argument("--clone-portable-data", type=Path)
    parser.add_argument("--standard-uninstall", action="store_true")
    parser.add_argument("--remove-data", action="store_true")
    args = parser.parse_args(argv)
    if (args.standard_install is not None and args.standard_uninstall
            or args.clone_portable_data is not None and args.standard_install is None
            or args.remove_data and not args.standard_uninstall
            or (args.standard_uninstall or args.standard_install is not None)
            and (args.standard_data is None or args.smoke)):
        parser.error("Invalid Standard lifecycle arguments")
    script = check_path(Path(__file__).absolute(), file=True)
    root = script.parent
    with package_use_lock(root):
        return _run_locked(root, args)


def _run_locked(root, args):
    def progress(name, entries, total_entries, size, total_size):
        if not args.smoke:
            print(f"GAM-VERIFY {name} {entries}/{total_entries} {size}/{total_size}", flush=True)

    if not args.smoke:
        print("Game Archive Manager - checking bundled runtime integrity...", flush=True)
    edition = "portable" if args.standard_data is None else "standard"
    executable, site = verify_payload(root, args.manifest_sha, progress=progress,
                                      expected_edition=edition)
    if not args.smoke:
        print("GAM-VERIFIED - opening workspace...", flush=True)
    if Path(sys.executable).resolve() != executable.resolve() or not sys.flags.isolated or not sys.flags.no_site:
        raise ValueError("Use the sealed, isolated embedded interpreter, not host Python")
    if args.standard_install is not None or args.standard_uninstall:
        sys.path.insert(0, str(site))
        if args.standard_install is not None:
            from game_archive_manager.core.windows_registration import install_registered_standard
            from game_archive_manager import __version__
            target = args.standard_install.absolute()
            data = args.standard_data.absolute()
            if target == data or target in data.parents or data in target.parents:
                raise ValueError("Choose an installation location separate from application data")
            print("GAM-INSTALLING", flush=True)
            source = getattr(args, "clone_portable_data", None)
            if source is None:
                install_registered_standard(root, target, args.manifest_sha, __version__, confirmed=True)
            else:
                from game_archive_manager.core.library_clone import install_with_portable_clone
                install_with_portable_clone(source, data, root, target,
                    lambda: install_registered_standard(root, target, args.manifest_sha, __version__, confirmed=True))
            print("GAM-INSTALLED", flush=True)
        else:
            from game_archive_manager.core.maintenance_worker import launch_uninstaller
            launch_uninstaller(root, site, args.standard_data, remove_data=args.remove_data)
        return 0
    # No host/user site, AppData, or working-directory dependency.
    for key in tuple(os.environ):
        if key.upper().startswith(("PYTHON", "PIP_", "QT_PLUGIN", "QML", "QTWEBENGINE")):
            del os.environ[key]
    with tempfile.TemporaryDirectory(prefix=".gam-session-", dir=root) as temp:
        os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp, APPDATA=temp,
                          LOCALAPPDATA=temp, XDG_CACHE_HOME=temp, XDG_CONFIG_HOME=temp)
        sys.path.insert(0, str(site))
        os.chdir(root)
        from game_archive_manager.core.maintenance_worker import cleanup_completed_workers
        cleanup_completed_workers(root)
        from game_archive_manager.application_startup import main as application_main
        location = (["--portable-root", str(root)] if args.standard_data is None
                    else ["--standard-data", str(args.standard_data)])
        native = os.environ.pop("GAM_NATIVE_LAUNCHER", None)
        launcher = None
        if native is not None:
            candidate = check_path(native, file=True)
            if candidate != root / "GAM.exe":
                raise ValueError("Native launcher must belong to this exact package")
            launcher = candidate
        def ready():
            try:
                from game_archive_manager.core.package_maintenance import mark_runtime_ready
                mark_runtime_ready(root, args.manifest_sha)
            except (OSError, ValueError, RuntimeError) as exc:
                print("GAM maintenance evidence retained: " + str(exc), flush=True)
        return application_main(location + ["--qualification"]
                                + (["--smoke"] if args.smoke else []), native_launcher=launcher,
                                ready_callback=None if args.smoke else ready, package_manifest=args.manifest_sha)


if __name__ == "__main__":
    raise SystemExit(main())
