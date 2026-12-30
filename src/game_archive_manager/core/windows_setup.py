"""Build a single-file Windows setup from an explicitly reviewed Standard package."""
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED
from uuid import uuid4

from .portable_bootstrap import check_path, verify_payload
from .standard_installation import _inventory
from .package_maintenance import _snapshot


def build_windows_setup(source, target, manifest_sha, *, confirmed=False):
    if confirmed is not True:
        raise PermissionError("Explicit standalone installer build required")
    if os.name != "nt":
        raise RuntimeError("Windows setup compilation requires Windows")
    source = check_path(source)
    target = Path(target)
    if not target.is_absolute() or target.exists() or target.is_symlink():
        raise ValueError("Choose a new absolute installer file")
    check_path(target.parent)
    if source == target or source in target.parents:
        raise ValueError("Installer output must be outside its reviewed source")
    verify_payload(source, manifest_sha, expected_edition="standard")
    expected = _snapshot(source)
    files, directories = _inventory(source)
    if (expected["Launch-GAM.cmd"] is not None
            or not {"GAM.exe", "Launch-GAM.py", "portable-manifest.json", "app/python/python.exe"}.issubset(files)):
        raise ValueError("Complete reviewed Standard package required")
    windows = Path(os.environ["WINDIR"])
    compiler = next((windows / "Microsoft.NET" / platform / "v4.0.30319" / "csc.exe"
                     for platform in ("Framework64", "Framework")
                     if (windows / "Microsoft.NET" / platform / "v4.0.30319" / "csc.exe").is_file()), None)
    if compiler is None:
        raise RuntimeError("Windows .NET Framework C# compiler unavailable")
    icon = check_path(source / "app/site/game_archive_manager/assets/branding/app_icon.ico", file=True)
    template = Path(__file__).resolve().parent.parent / "assets/branding/GamSetup.cs"
    with tempfile.TemporaryDirectory(prefix="gam-setup-build-", dir=target.parent) as temporary:
        work = Path(temporary)
        archive = work / "payload.zip"
        with ZipFile(archive, "x", compression=ZIP_DEFLATED, compresslevel=3) as output:
            for name in sorted(directories):
                output.write(check_path(source / name), name + "/")
            for name in sorted(files):
                output.write(check_path(source / name, file=True), name)
        # Verify the actual compressed bytes against the original file inventory,
        # including launcher/bootstrap not covered by the runtime manifest.
        with ZipFile(archive) as packed:
            if set(packed.namelist()) != set(files) | {name + "/" for name in directories}:
                raise ValueError("Setup archive inventory mismatch")
            for name, expected_hash in files.items():
                digest = sha256()
                with packed.open(name) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != expected_hash:
                    raise ValueError("Setup payload changed during packaging")
        if _snapshot(source) != expected:
            raise ValueError("Reviewed Standard source changed during setup build")
        payload_hash = sha256()
        with archive.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                payload_hash.update(chunk)
        text = template.read_text(encoding="utf-8")
        if text.count("__GAM_SETUP_SHA__") != 1 or text.count("__GAM_SETUP_BYTES__") != 1:
            raise ValueError("Invalid setup template")
        code = work / "GamSetup.cs"
        code.write_text(text.replace("__GAM_SETUP_SHA__", payload_hash.hexdigest())
                        .replace("__GAM_SETUP_BYTES__", str(archive.stat().st_size)), encoding="utf-8")
        stub = work / "Setup.exe"
        result = subprocess.run([str(compiler), "/nologo", "/target:winexe", "/optimize+",
                                 "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
                                 "/reference:System.IO.Compression.dll", f"/win32icon:{icon}",
                                 f"/out:{stub}", str(code)], capture_output=True, text=True, timeout=60)
        if result.returncode or not stub.is_file():
            raise RuntimeError("Setup compilation failed: " + result.stdout + result.stderr)
        # A Windows TemporaryDirectory may have a protected, owner-only DACL.
        # Renaming its file into the destination preserves that DACL and can
        # deny the same user's unelevated Explorer session access. Create a
        # new sibling instead, inheriting the destination's existing ACL.
        # No permission changes, explicit grants or security bypasses.
        pending = target.parent / (".gam-setup-publish-" + uuid4().hex + ".tmp")
        created = False
        try:
            with pending.open("xb") as output:
                created = True
                for component in (stub, archive):
                    with component.open("rb") as stream:
                        shutil.copyfileobj(stream, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            # Same-directory atomic publication; Windows refuses an existing
            # destination. The private compilation stub is never published.
            pending.rename(target)
            created = False
        finally:
            if created:
                pending.unlink()
    return target
