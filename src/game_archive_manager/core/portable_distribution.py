"""Export a closed reviewed embedded package without its machine-bound data.

Only the sealed interpreter/site trees are copied. The new Portable package
is initialized on its own media at launch; legacy generated runtime receipts,
libraries and work files are neither copied nor adopted.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re

from . import portable_bootstrap
from .runtime_package import _verify_package, _RECEIPT, _read_marker
from .package_files import copy_tree as _copy_tree



def create_portable_distribution(target, site, interpreter, source_sha, expected, *,
                                 development_mode=False, confirmed=False, native_launcher=None, edition="portable", setup_target=None):
    if setup_target is not None:
        if edition != "standard":
            raise ValueError("Only Standard has a graphical installer")
        setup_target = Path(setup_target)
        if not setup_target.is_absolute() or setup_target.exists() or setup_target.is_symlink():
            raise ValueError("Choose an unused absolute setup output file")
        portable_bootstrap.check_path(setup_target.parent)
        if Path(target) in setup_target.parents or setup_target == Path(target):
            raise ValueError("Setup output must be outside the distribution")
    if edition not in {"standard", "portable"}:
        raise ValueError("Unknown package edition")
    if edition == "standard" and (os.name != "nt" or native_launcher is False):
        raise ValueError("Standard distribution requires the branded Windows launcher")
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new Portable qualification package required")
    if (not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", source_sha)
            or set(expected) != {"site", "python"}):
        raise ValueError("Exact reviewed package inventories are required")
    target = Path(target)
    if not target.is_absolute() or target.exists() or target.is_symlink():
        raise ValueError("Choose a new absolute Portable qualification directory")
    portable_bootstrap.check_path(target.parent)
    site, interpreter = map(portable_bootstrap.check_path, (site, interpreter))
    if any(target == source or target in source.parents or source in target.parents
           for source in (site, interpreter)):
        raise ValueError("Portable export must be separate from its sealed input")
    version = portable_bootstrap.runtime_version(site)
    target.mkdir()
    app = target / "app"
    app.mkdir()
    _copy_tree(site, app / "site")
    _copy_tree(interpreter, app / "python")
    # Check copied bytes against the independent original package inventory,
    # not a manifest created from whichever bytes happened to be copied.
    for name, expected_tree in expected.items():
        if portable_bootstrap.inventory(app / name) != expected_tree:
            raise ValueError(f"Portable {name} does not match the reviewed original")
    manifest = {"format": 2, "source_sha": source_sha, "edition": edition,
                "version": version, **expected}
    raw = portable_bootstrap.canonical(manifest)
    digest = sha256(raw).hexdigest()
    with (target / "portable-manifest.json").open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    bootstrap = Path(portable_bootstrap.__file__).read_bytes()
    with (target / "Launch-GAM.py").open("xb") as output:
        output.write(bootstrap)
    if edition == "portable":
        with (target / "Launch-GAM.cmd").open("x", encoding="ascii", newline="\r\n") as output:
            output.write('@echo off\n"%~dp0app\\python\\python.exe" -I -S -B '
                         '"%~dp0Launch-GAM.py" --manifest-sha ' + digest + ' %*\n')
    portable_bootstrap.verify_payload(target, digest, expected_edition=edition, expected_version=version)
    icon = app / "site" / "game_archive_manager" / "assets" / "branding" / "app_icon.ico"
    if edition == "standard" or native_launcher is True or (native_launcher is None and os.name == "nt" and icon.is_file()):
        from .windows_launcher import build_windows_launcher
        portable_bootstrap.check_path(icon, file=True)
        build_windows_launcher(target / "GAM.exe", icon, digest, edition=edition)
    result = {"manifest_sha256": digest, "source_sha": source_sha}
    if setup_target is not None:
        from .windows_setup import build_windows_setup
        result["setup_executable"] = str(build_windows_setup(target, setup_target, digest, confirmed=True))
    return result


def export_verified_portable(source_root, runtime_id, profile, package_sha, gate_receipt,
                             target, *, development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new Portable qualification export required")
    runtime, _gate, site, executable = _verify_package(source_root, runtime_id, "portable",
        profile, package_sha, gate_receipt, development_mode=True)
    interpreter = runtime.checked_path("app") / "python"
    if executable != interpreter / "python.exe":
        raise ValueError("Portable export requires the sealed embedded interpreter")
    raw, _ = _read_marker(runtime.checked_path("logs") / _RECEIPT)
    if sha256(raw).hexdigest() != package_sha:
        raise ValueError("Original package receipt changed")
    receipt = json.loads(raw)
    expected = {}
    for key, field in (("site", "site"), ("python", "interpreter")):
        value = receipt[field]
        expected[key] = {k: v for k, v in value.items() if k != "identity"}
    return create_portable_distribution(target, site, interpreter, receipt["source_sha"], expected,
                                        development_mode=True, confirmed=True)
