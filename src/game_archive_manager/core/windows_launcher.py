"""Build a branded native Windows launcher without altering sealed interpreter bytes."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile


def build_windows_launcher(target, icon, manifest_sha, *, edition="portable"):
    if os.name != "nt":
        raise RuntimeError("Windows launcher compilation requires Windows")
    if (edition not in {"standard", "portable"}
            or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha)):
        raise ValueError("Exact launcher edition and manifest digest required")
    target, icon = Path(target), Path(icon)
    if target.exists() or target.is_symlink() or not icon.is_file():
        raise ValueError("Choose an unused launcher destination and approved icon")
    windows = Path(os.environ["WINDIR"])
    compilers = [windows / "Microsoft.NET" / platform / "v4.0.30319" / "csc.exe"
                 for platform in ("Framework64", "Framework")]
    compiler = next((p for p in compilers if p.is_file()), None)
    if compiler is None:
        raise RuntimeError("Windows .NET Framework C# compiler unavailable")
    source = Path(__file__).resolve().parent.parent / "assets" / "branding" / "GamLauncher.cs"
    text = source.read_text(encoding="utf-8")
    if text.count("__GAM_MANIFEST_SHA__") != 1 or text.count("__GAM_EDITION__") != 1:
        raise ValueError("Launcher template does not contain exact qualification placeholders")
    text = text.replace("__GAM_MANIFEST_SHA__", manifest_sha).replace("__GAM_EDITION__", edition)
    with tempfile.TemporaryDirectory(prefix="gam-launcher-build-") as work:
        source = Path(work) / "GamLauncher.cs"
        exe = Path(work) / "GAM.exe"
        source.write_text(text, encoding="utf-8")
        result = subprocess.run([str(compiler), "/nologo", "/target:winexe", "/optimize+",
                                 "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
                                 f"/win32icon:{icon}", f"/out:{exe}", str(source)],
                                capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not exe.is_file():
            raise RuntimeError("Launcher compilation failed: " + result.stdout + result.stderr)
        with target.open("xb") as output:
            output.write(exe.read_bytes())
    return target
