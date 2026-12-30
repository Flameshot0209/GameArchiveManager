"""Generated manifest and package-inventory refusal tests."""
from pathlib import Path
from zipfile import ZipFile
import pytest

from game_archive_manager.core import runtime_package as p

DEV = {"development_mode": True, "confirmed": True}


def _wheel(directory, name, version, extra=None):
    path = directory / f"{name}-{version}-py3-none-any.whl"
    with ZipFile(path, "w") as z:
        z.writestr(f"{name}-{version}.dist-info/METADATA",
                   f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        z.writestr(f"{name}/__init__.py", "# generated fixture")
        if extra is not None:
            z.writestr(extra.replace("\\", "/"), b"unsafe generated member")
    # On Windows ZipInfo normalizes backslashes when writing. Inject the
    # actual raw name in both local and central headers after construction.
    if extra is not None and "\\" in extra:
        safe = extra.replace("\\", "/").encode()
        raw = path.read_bytes()
        assert raw.count(safe) == 2
        path.write_bytes(raw.replace(safe, extra.encode()))
    return path


def _wheelhouse(tmp_path):
    parent = tmp_path.resolve(strict=True)
    for name, version in p._PINS.items():
        _wheel(parent, name, version)
    return parent


def test_manifest_requires_explicit_confirmation_and_independent_digest(tmp_path):
    root = _wheelhouse(tmp_path)
    with pytest.raises(PermissionError):
        p.create_manifest(root, "a" * 40, development_mode=True)
    assert not (root / p._MANIFEST).exists()
    digest = p.create_manifest(root, "a" * 40, **DEV)
    reviewed = p.inspect_manifest(root, digest)
    assert reviewed["source_sha"] == "a" * 40 and len(reviewed["wheels"]) == len(p._PINS)
    original = (root / p._MANIFEST).read_bytes()
    with pytest.raises(FileExistsError):
        p.create_manifest(root, "b" * 40, **DEV)
    with pytest.raises(ValueError):
        p.inspect_manifest(root, "b" * 64)
    assert (root / p._MANIFEST).read_bytes() == original


def test_manifest_refuses_changed_wheel(tmp_path):
    root = _wheelhouse(tmp_path)
    digest = p.create_manifest(root, "a" * 40, **DEV)
    with next(root.glob("pyside6-*.whl")).open("ab") as f:
        f.write(b"changed")
    with pytest.raises(ValueError):
        p.inspect_manifest(root, digest)


@pytest.mark.parametrize("member", ("../escape", "/absolute", "folder/../escape", "folder\\escape",
                                   "pyside6/__INIT__.py", "unsafe:stream"))
def test_manifest_refuses_unsafe_wheel_members(tmp_path, member):
    root = _wheelhouse(tmp_path)
    _wheel(root, "pyside6", p._PINS["pyside6"], extra=member)
    with pytest.raises(ValueError):
        p.create_manifest(root, "a" * 40, **DEV)
    assert not (root / p._MANIFEST).exists()


def test_inventory_detects_same_size_content_and_directory_replacement(tmp_path):
    root = tmp_path.resolve(strict=True) / "owned"
    root.mkdir()
    (root / "module.py").write_text("abc")
    first = p._tree(root)
    (root / "module.py").write_text("xyz")
    assert p._tree(root)["sha256"] != first["sha256"]
    (root / "module.py").write_text("abc")
    assert p._tree(root) == first
    root.rename(root.with_name("retained"))
    root.mkdir()
    (root / "module.py").write_text("abc")
    assert p._tree(root)["identity"] != first["identity"]


def test_install_refuses_without_confirmation_before_creating_runtime(tmp_path):
    root = _wheelhouse(tmp_path)
    target = root / "not-created"
    with pytest.raises(PermissionError):
        p.install_package(root, "a" * 64, target, "portable", "balanced", development_mode=True)
    assert not target.exists()


def test_unofficial_embedded_interpreter_refused(tmp_path):
    path = tmp_path.resolve(strict=True) / "not-official.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("python.exe", "not an interpreter")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="official SHA256"):
        p._verified_embed(path)
    assert path.read_bytes() == before
