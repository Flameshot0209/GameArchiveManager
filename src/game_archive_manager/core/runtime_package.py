"""Opt-in offline package candidate for generated Standard and Portable roots.

The reviewed wheelhouse is installed into a new selected runtime, not the
host interpreter. An optional pinned official Windows embedded interpreter
is sealed alongside the package; initial offline installation uses Python
3.14 with pip. No production launch, migration or uninstall. Partial evidence
is retained for review. No network is used by install or generated launch.
"""
import argparse
from email.parser import BytesParser
from hashlib import sha256
import json
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
from zipfile import ZipFile

from .runtime_child import isolated_module_command
from .runtime_root import RuntimeConfig, RuntimeRoot, _directory, _read_marker, _volume, normalize_relative_path
from .runtime_workload_gate import RuntimeWorkloadGate

_DEV = {"development_mode": True, "confirmed": True}
_PINS = {"game_archive_manager": "0.1.2", "pyside6": "6.12.1",
         "pyside6_addons": "6.12.1", "pyside6_essentials": "6.12.1", "shiboken6": "6.12.1",
         "pyside6_webengine": "6.12.1.140", "pyside6_pdf": "6.12.1.140",
         "cryptography": "51.0.1", "cffi": "2.1.1", "pycparser": "3.12"}
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_WHEEL = re.compile(r"([A-Za-z0-9_]+)-([0-9.]+)-[A-Za-z0-9_.-]+\.whl\Z")
_MAX_WHEEL = 1024**3
_MAX_EXPANDED = 3 * 1024**3
_MAX_MEMBERS = 50000
_MIB = 1024**2
_MANIFEST = "wheelhouse.json"
_RECEIPT = "generated-package.json"
# Python Software Foundation published SHA-256, Windows x64 embeddable
# CPython 3.14.8: https://www.python.org/downloads/release/python-3148/
_EMBED_SHA = "a93abe456ab01bd96d7a085b3cdb6566b3063f4241360d114142fbdb07f0a310"
_EMBED_LIMIT = 32 * _MIB



def _canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _identity(path):
    info = _directory(path)
    return info.st_dev, info.st_ino


def _file(path, *, maximum):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_ino <= 0
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 <= info.st_size <= maximum):
        raise ValueError("An ordinary bounded package file is required.")
    return info


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _digest(path, *, maximum=_MAX_WHEEL, copy_to=None):
    info = _file(path, maximum=maximum)
    digest = sha256()
    count = 0
    with path.open("rb") as source:
        if _signature(os.fstat(source.fileno())) != _signature(info):
            raise ValueError("Package file changed before reading.")
        while block := source.read(_MIB):
            count += len(block)
            if count > info.st_size:
                raise ValueError("Package file exceeded its reviewed size.")
            digest.update(block)
            if copy_to is not None:
                copy_to.write(block)
        if _signature(os.fstat(source.fileno())) != _signature(info):
            raise ValueError("Package file changed during reading.")
    if count != info.st_size or _signature(_file(path, maximum=maximum)) != _signature(info):
        raise ValueError("Package file changed after reading.")
    return count, digest.hexdigest()


def _member_name(name):
    path = PurePosixPath(name)
    parts = name.rstrip("/").split("/")
    reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                *(f"lpt{i}" for i in range(1, 10))}
    if (not name or path.is_absolute() or any(c in name for c in '\\:<>|"*?')
            or any(ord(c) < 32 for c in name)
            or any(piece in ("", ".", "..") or piece.endswith((".", " "))
                   or piece.split(".", 1)[0].casefold() in reserved for piece in parts)):
        raise ValueError("Unsafe package member.")
    return name.rstrip("/").casefold()


def _wheel_info(path):
    match = _WHEEL.fullmatch(path.name)
    if not match:
        raise ValueError("Unexpected wheel filename.")
    name, version = match.group(1).lower(), match.group(2)
    if _PINS.get(name) != version:
        raise ValueError("Wheel does not match exact candidate dependency pins.")
    info = _file(path, maximum=_MAX_WHEEL)
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if not 0 < len(entries) <= _MAX_MEMBERS:
            raise ValueError("Wheel exceeds member bound.")
        names, expanded, metadata = set(), 0, []
        for entry in entries:
            if entry.orig_filename != entry.filename:
                raise ValueError("Wheel member required OS-independent unmodified name.")
            normalized = _member_name(entry.orig_filename)
            if normalized in names or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1:
                raise ValueError("Duplicate, linked or encrypted wheel member.")
            names.add(normalized)
            expanded += entry.file_size
            if expanded > _MAX_EXPANDED:
                raise ValueError("Wheel exceeds expanded size limit.")
            if normalized.endswith(".dist-info/metadata"):
                if entry.file_size > 65536:
                    raise ValueError("Wheel metadata exceeds bound.")
                metadata.append(BytesParser().parsebytes(archive.read(entry)))
        if len(metadata) != 1:
            raise ValueError("Exact wheel metadata required.")
        meta_name = re.sub(r"[-_.]+", "_", metadata[0].get("Name", "")).lower()
        if (meta_name, metadata[0].get("Version")) != (name, version):
            raise ValueError("Wheel metadata differs from expected name and version.")
    if _signature(_file(path, maximum=_MAX_WHEEL)) != _signature(info):
        raise ValueError("Wheel changed during inspection.")
    size, digest = _digest(path)
    return {"name": name, "filename": path.name, "version": version,
            "bytes": size, "expanded_bytes": expanded, "sha256": digest}


def _inspect_wheels(directory):
    _directory(directory)
    entries = []
    for p in directory.iterdir():
        if p.name != _MANIFEST:
            entries.append(p)
            if len(entries) > len(_PINS):
                raise ValueError("Extra package wheelhouse entries.")
    rows = [_wheel_info(p) for p in sorted(entries)]
    if len(rows) != len(_PINS) or {row["name"] for row in rows} != set(_PINS):
        raise ValueError("Exact seven pinned package wheels required, with no extra files.")
    if sum(row["expanded_bytes"] for row in rows) > _MAX_EXPANDED:
        raise ValueError("Wheelhouse exceeds total expanded size bound.")
    return rows


def create_manifest(wheelhouse, source_sha, *, development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated wheelhouse manifest publication required.")
    if type(source_sha) is not str or not _SHA.fullmatch(source_sha):
        raise ValueError("Exact supplied source commit SHA required.")
    path = Path(wheelhouse)
    rows = _inspect_wheels(path)
    raw = _canonical({"version": 1, "source_sha": source_sha, "wheels": rows})
    with (path / _MANIFEST).open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return sha256(raw).hexdigest()


def inspect_manifest(wheelhouse, expected_sha):
    path = Path(wheelhouse)
    _directory(path)
    if type(expected_sha) is not str or not _HEX.fullmatch(expected_sha):
        raise ValueError("Independent wheelhouse manifest SHA256 required.")
    raw, _ = _read_marker(path / _MANIFEST)
    if sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Wheelhouse manifest differs from independent review.")
    try:
        evidence = json.loads(raw)
    except ValueError as exc:
        raise ValueError("Malformed wheelhouse manifest.") from exc
    if (type(evidence) is not dict or set(evidence) != {"version", "source_sha", "wheels"}
            or type(evidence["version"]) is not int or evidence["version"] != 1
            or type(evidence["source_sha"]) is not str or not _SHA.fullmatch(evidence["source_sha"])
            or _canonical(evidence) != raw or _inspect_wheels(path) != evidence["wheels"]):
        raise ValueError("Wheelhouse content differs from reviewed manifest.")
    return evidence


def _tree(root):
    before = _identity(root)
    rows = []
    total = 0
    def inaccessible(error):
        raise error
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=inaccessible):
        parent = Path(directory)
        if _identity(parent)[0] != before[0]:
            raise ValueError("Installed package directory crosses selected media.")
        for name in sorted(dirs):
            child = parent / name
            info = child.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_dev != before[0]:
                raise ValueError("Unexpected link, media or directory in installed package.")
            rows.append([child.relative_to(root).as_posix(), "directory"])
        for name in sorted(files):
            child = parent / name
            if _file(child, maximum=_MAX_WHEEL).st_dev != before[0]:
                raise ValueError("Installed package file crosses selected media.")
            count, digest = _digest(child)
            total += count
            rows.append([child.relative_to(root).as_posix(), count, digest])
        if len(rows) > _MAX_MEMBERS or total > _MAX_EXPANDED:
            raise ValueError("Installed package exceeds bounded inventory.")
    if _identity(root) != before:
        raise ValueError("Installed package directory changed during inventory.")
    rows.sort(key=lambda row: row[0])
    if not rows or len({row[0].casefold() for row in rows}) != len(rows):
        raise ValueError("Empty or ambiguous package inventory.")
    return {"identity": list(before), "entries": len(rows), "bytes": total,
            "sha256": sha256(_canonical(rows)).hexdigest()}


def _verified_embed(path):
    path = Path(path)
    _directory(path.parent)
    info = _file(path, maximum=_EMBED_LIMIT)
    with path.open("rb") as stream:
        if _signature(os.fstat(stream.fileno())) != _signature(info):
            raise ValueError("Embedded interpreter archive changed before read.")
        raw = stream.read(_EMBED_LIMIT + 1)
        if _signature(os.fstat(stream.fileno())) != _signature(info):
            raise ValueError("Embedded interpreter archive changed during read.")
    if (len(raw) != info.st_size or _signature(_file(path, maximum=_EMBED_LIMIT)) != _signature(info)
            or sha256(raw).hexdigest() != _EMBED_SHA):
        raise ValueError("Embedded interpreter archive differs from published official SHA256.")
    return raw


_PORTABLE_SCRIPT = """# Generated explicit launcher; no production startup.
import argparse, json, sys
from pathlib import Path
root = Path(__file__).resolve(strict=True).parents[2]
sys.path.insert(0, str(root / "app" / "site"))
from game_archive_manager.core.runtime_root import _read_marker
from game_archive_manager.core.runtime_package import launch_package
parser = argparse.ArgumentParser(description="Launch a reviewed installed generated workspace")
parser.add_argument("--receipt", type=Path, required=True)
parser.add_argument("--mode", choices=("standard", "portable"), required=True)
parser.add_argument("--profile", choices=("conservative", "balanced"), required=True)
parser.add_argument("--workspace", choices=("library", "acquisition"), required=True)
parser.add_argument("--confirm-new-run", action="store_true", required=True)
parser.add_argument("--smoke", action="store_true")
args = parser.parse_args()
raw, _ = _read_marker(args.receipt)
receipt = json.loads(raw)
raise SystemExit(launch_package(root, receipt["runtime_id"], args.mode, args.profile,
    receipt["package_receipt_sha256"], receipt["workload_receipt"], args.workspace,
    smoke=args.smoke, development_mode=True, confirmed=args.confirm_new_run))
"""


def _stage_embed(runtime, raw):
    directory = runtime.checked_path("app") / "python"
    directory.mkdir()
    identity = _identity(directory)
    with ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        names, total = set(), 0
        if not 0 < len(entries) <= 256:
            raise ValueError("Unexpected embedded interpreter archive membership.")
        for entry in entries:
            normalized = _member_name(entry.orig_filename)
            if (entry.orig_filename != entry.filename or "/" in normalized or entry.is_dir()
                    or normalized in names or stat.S_ISLNK(entry.external_attr >> 16)
                    or entry.flag_bits & 1):
                raise ValueError("Unexpected embedded interpreter member.")
            names.add(normalized)
            total += entry.file_size
            if total > 128 * _MIB:
                raise ValueError("Embedded interpreter exceeds expanded size bound.")
        required = {"python.exe", "python314.dll", "python314.zip", "python314._pth"}
        if not required.issubset(names):
            raise ValueError("Incomplete official embedded interpreter archive.")
        for entry in entries:
            if _identity(directory) != identity:
                raise ValueError("Embedded interpreter directory changed.")
            with archive.open(entry) as source, (directory / entry.filename).open("xb") as output:
                count = 0
                while block := source.read(_MIB):
                    count += len(block)
                    if count > entry.file_size:
                        raise ValueError("Embedded interpreter member exceeded declared size.")
                    output.write(block)
                if count != entry.file_size:
                    raise ValueError("Embedded interpreter member truncated.")
                output.flush()
                os.fsync(output.fileno())
    with (directory / "gam_portable_launch.py").open("x", encoding="ascii", newline="\n") as stream:
        stream.write(_PORTABLE_SCRIPT)
        stream.flush()
        os.fsync(stream.fileno())
    with (directory / "Launch-Generated.cmd").open("x", encoding="ascii", newline="\r\n") as stream:
        stream.write('@echo off\n"%~dp0python.exe" -I -S -B "%~dp0gam_portable_launch.py" %*\n')
        stream.flush()
        os.fsync(stream.fileno())
    return directory


def _env(runtime):
    env = dict(os.environ)
    for key in tuple(env):
        if key.upper().startswith(("PYTHON", "PIP_", "QT_PLUGIN", "QML", "QTWEBENGINE")):
            del env[key]
    temp = str(runtime.checked_path("temp"))
    cache = str(runtime.checked_path("cache"))
    data = str(runtime.checked_path("data"))
    env.update(TEMP=temp, TMP=temp, TMPDIR=temp, XDG_CACHE_HOME=cache, XDG_CONFIG_HOME=data,
               LOCALAPPDATA=cache, APPDATA=data)
    return env


def _preflight(wheelhouse, manifest_sha, target, mode, profile, embedded_python):
    if sys.version_info[:2] != (3, 14) or sys.platform != "win32":
        raise ValueError("Generated Windows candidate requires explicit Python 3.14 with pip.")
    config = RuntimeConfig(mode, profile)
    if config.profile not in ("conservative", "balanced"):
        raise ValueError("Generated application workspace is not qualified for Performance.")
    target = Path(target)
    if (not target.is_absolute() or not target.name or len(target.name) > 180
            or normalize_relative_path(target.name) != target.name or "\\" in target.name):
        raise ValueError("Explicit new safe absolute runtime target required.")
    _directory(target.parent)
    _volume(target.parent, writable=True)
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError("New generated runtime directory required; existing paths are never adopted.")
    reviewed = inspect_manifest(wheelhouse, manifest_sha)
    embed = None if embedded_python is None else _verified_embed(embedded_python)
    projected = 2 * sum(row["expanded_bytes"] + row["bytes"] for row in reviewed["wheels"]) + 256 * _MIB
    if embed is not None:
        projected += 128 * _MIB
    available = shutil.disk_usage(target.parent).free
    if available < projected:
        raise OSError("Insufficient observed storage for the isolated package candidate.")
    return config, target, reviewed, embed, projected, available


def preview_installation(wheelhouse, manifest_sha, target, mode, profile, *,
                         embedded_python=None, development_mode=False):
    if development_mode is not True:
        raise PermissionError("Explicit generated package preview required.")
    _, _, reviewed, embed, required, free = _preflight(wheelhouse, manifest_sha, target, mode, profile, embedded_python)
    return {"version": 1, "source_sha": reviewed["source_sha"], "manifest_sha256": manifest_sha,
            "mode": mode, "profile": profile, "wheel_count": len(reviewed["wheels"]),
            "embedded_python": embed is not None, "required_bytes": required, "available_bytes": free}


def install_package(wheelhouse, manifest_sha, target, mode, profile, *, embedded_python=None, development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new generated package installation required.")
    config, target, reviewed, embed, _, _ = _preflight(wheelhouse, manifest_sha, target, mode, profile, embedded_python)
    wheelhouse = Path(wheelhouse)
    runtime = RuntimeRoot.create(target, config, **_DEV)
    gate = RuntimeWorkloadGate.create(runtime, **_DEV)
    app = runtime.checked_path("app")
    inputs, site = app / "package-input", app / "site"
    inputs.mkdir()
    inputs_id = _identity(inputs)
    site.mkdir()
    site_id = _identity(site)
    copies = []
    for wheel in reviewed["wheels"]:
        runtime.checked_path("app")
        if _identity(inputs) != inputs_id:
            raise ValueError("Package input directory changed.")
        source, destination = wheelhouse / wheel["filename"], inputs / wheel["filename"]
        with destination.open("xb") as output:
            observed = _digest(source, copy_to=output)
            output.flush()
            os.fsync(output.fileno())
        if observed != (wheel["bytes"], wheel["sha256"]) or _digest(destination) != observed:
            raise ValueError("Package input changed during verified copy.")
        copies.append(str(destination))
    interpreter = None if embed is None else _stage_embed(runtime, embed)
    env = _env(runtime)
    if _identity(site) != site_id or any(site.iterdir()):
        raise ValueError("Generated package destination changed.")
    args = [sys.executable, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
            "--no-input", "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile",
            "--no-warn-script-location", "--target", str(site), *copies]
    subprocess.run(args, env=env, cwd=runtime.checked_path("work"), check=True, timeout=600)
    if _identity(site) != site_id or _identity(inputs) != inputs_id:
        raise ValueError("Generated package directory changed during installation.")
    if inspect_manifest(wheelhouse, manifest_sha) != reviewed:
        raise ValueError("Original wheelhouse changed during installation.")
    # The PySide6 meta-package pins separately distributed QtWebEngine and
    # QtPdf wheels. Refuse to seal a partial package even if pip --no-deps
    # reported success. Probe from the installed tree with no host site.
    probe = (
        "import sys,importlib.metadata as m; from pathlib import Path; "
        "root=Path(sys.argv[1]); sys.path.insert(0,str(root)); "
        "import game_archive_manager as app; from PySide6 import QtCore,QtWebEngineCore,QtPdf; "
        "import cryptography,cffi,pycparser; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; "
        "key=Ed25519PrivateKey.generate(); key.public_key().verify(key.sign(b'GAM probe'), b'GAM probe'); "
        "assert all(Path(mod.__file__).is_relative_to(root) for mod in (app,QtCore,QtWebEngineCore,QtPdf,cryptography,cffi,pycparser)); "
        "import json; pins=json.loads(sys.argv[2]); "
        "assert all(m.version(name)==version for name,version in pins.items())"
    )
    executable = sys.executable if interpreter is None else str(interpreter / "python.exe")
    subprocess.run([executable, "-I", "-S", "-B", "-c", probe, str(site), json.dumps(_PINS)],
                   env=env, cwd=runtime.checked_path("work"), check=True, timeout=120)
    inventory = _tree(site)
    gate.require_runtime(runtime)
    gate_receipt = gate.receipt()
    receipt = {"version": 2, "runtime_id": runtime.runtime_id, "mode": mode, "profile": profile,
               "interpreter": None if interpreter is None else _tree(interpreter),
               "manifest_sha256": manifest_sha, "source_sha": reviewed["source_sha"], "site": inventory,
               "gate_sha256": sha256(gate_receipt.encode("ascii")).hexdigest()}
    if embedded_python is not None and _verified_embed(embedded_python) != embed:
        raise ValueError("Original embedded interpreter archive changed during installation.")
    raw = _canonical(receipt)
    path = runtime.checked_path("logs") / _RECEIPT
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return {"runtime_id": runtime.runtime_id, "package_receipt_sha256": sha256(raw).hexdigest(),
            "workload_receipt": gate_receipt, "source_sha": reviewed["source_sha"]}


def _verify_package(target, runtime_id, mode, profile, package_sha, gate_receipt, *, development_mode=False):
    if development_mode is not True:
        raise PermissionError("Explicit generated package verification required.")
    if type(package_sha) is not str or not _HEX.fullmatch(package_sha):
        raise ValueError("Independent package receipt SHA256 required.")
    runtime = RuntimeRoot.open(Path(target), runtime_id, RuntimeConfig(mode, profile), development_mode=True)
    raw, _ = _read_marker(runtime.checked_path("logs") / _RECEIPT)
    if sha256(raw).hexdigest() != package_sha:
        raise ValueError("Generated package receipt differs from independent review.")
    expected = json.loads(raw)
    keys = {"version", "runtime_id", "mode", "profile", "manifest_sha256", "source_sha", "site", "gate_sha256"}
    if (type(expected) is not dict or type(expected.get("version")) is not int
            or expected["version"] not in (1, 2)
            or set(expected) != (keys if expected["version"] == 1 else keys | {"interpreter"})
            or _canonical(expected) != raw or (expected["runtime_id"], expected["mode"], expected["profile"]) !=
            (runtime_id, mode, profile) or type(gate_receipt) is not str
            or sha256(gate_receipt.encode("ascii")).hexdigest() != expected["gate_sha256"]):
        raise ValueError("Generated package receipt evidence is inconsistent.")
    gate = RuntimeWorkloadGate.open(runtime, gate_receipt, **_DEV)
    site = runtime.checked_path("app") / "site"
    if _tree(site) != expected["site"]:
        raise ValueError("Installed package contents differ from original sealed inventory.")
    interpreter = runtime.checked_path("app") / "python"
    interpreter_evidence = expected.get("interpreter")
    if interpreter_evidence is not None:
        if _tree(interpreter) != interpreter_evidence:
            raise ValueError("Embedded interpreter differs from original sealed inventory.")
        executable = interpreter / "python.exe"
    else:
        try:
            interpreter.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Unsealed interpreter directory refused.")
        executable = Path(sys.executable)
    return runtime, gate, site, executable


def verify_package(target, runtime_id, mode, profile, package_sha, gate_receipt, *, development_mode=False):
    return _verify_package(target, runtime_id, mode, profile, package_sha, gate_receipt,
                           development_mode=development_mode)[:3]


def launch_package(target, runtime_id, mode, profile, package_sha, gate_receipt, workspace,
                   *, smoke=False, development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new generated workspace launch required.")
    if workspace not in ("library", "acquisition"):
        raise ValueError("Only generated library or acquisition workspace is permitted.")
    runtime, gate, site, executable = _verify_package(target, runtime_id, mode, profile, package_sha,
                                        gate_receipt, development_mode=True)
    module = ("game_archive_manager.library.generated_library_workspace" if workspace == "library"
              else "game_archive_manager.library.generated_acquisition_workspace")
    # -I and -S exclude host site packages, user site and PYTHONPATH. The
    # independently verified package directory is the sole added import root.
    program, args = isolated_module_command(site, module,
        ["--development-mode", "--runtime-root", str(runtime.root), "--runtime-mode", mode,
         "--runtime-profile", profile, "--runtime-id", runtime_id, "--workload-receipt",
         gate.receipt(), "--confirm-runtime-run"], executable=executable)
    if smoke:
        args.append("--smoke")
    result = subprocess.run([program, *args], env=_env(runtime), cwd=runtime.checked_path("work"),
                            timeout=120 if smoke else None)
    if result.returncode != 0:
        raise RuntimeError("Generated installed workspace did not close successfully.")
    return result.returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    manifest = sub.add_parser("manifest")
    manifest.add_argument("--wheelhouse", required=True, type=Path)
    manifest.add_argument("--source-sha", required=True)
    preview = sub.add_parser("preview")
    install = sub.add_parser("install")
    for p in (preview, install):
        p.add_argument("--wheelhouse", required=True, type=Path)
        p.add_argument("--manifest-sha", required=True)
        p.add_argument("--embedded-python", type=Path, help="Official pinned Windows x64 Python 3.14.8 embeddable ZIP")
    launch = sub.add_parser("launch")
    launch.add_argument("--runtime-id", required=True)
    launch.add_argument("--package-sha", required=True)
    launch.add_argument("--workload-receipt", required=True)
    launch.add_argument("--workspace", choices=("library", "acquisition"), required=True)
    launch.add_argument("--smoke", action="store_true")
    for p in (preview, install, launch):
        p.add_argument("--target", required=True, type=Path)
        p.add_argument("--mode", choices=("standard", "portable"), required=True)
        p.add_argument("--profile", choices=("conservative", "balanced"), required=True)
    for p in (manifest, preview, install, launch):
        p.add_argument("--development-mode", action="store_true", required=True)
        if p is not preview:
            p.add_argument("--confirm", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.action == "manifest":
        print(create_manifest(args.wheelhouse, args.source_sha, **_DEV))
    elif args.action == "preview":
        print(json.dumps(preview_installation(args.wheelhouse, args.manifest_sha, args.target, args.mode,
                                               args.profile, embedded_python=args.embedded_python,
                                               development_mode=True), sort_keys=True))
    elif args.action == "install":
        print(json.dumps(install_package(args.wheelhouse, args.manifest_sha, args.target,
                                         args.mode, args.profile, embedded_python=args.embedded_python, **_DEV), sort_keys=True))
    else:
        return launch_package(args.target, args.runtime_id, args.mode, args.profile, args.package_sha,
                              args.workload_receipt, args.workspace, smoke=args.smoke, **_DEV)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
