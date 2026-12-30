"""Real Ed25519 verification, synthetic bytes and keys only."""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from dataclasses import replace
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from game_archive_manager.core.portable_bootstrap import canonical
from game_archive_manager.core.signed_updates import verify_release, stage_release


@pytest.fixture
def release():
    key = Ed25519PrivateKey.generate()
    payload = b"synthetic update archive bytes"
    doc = {"format": 1, "application": "Game Archive Manager",
           "version": "1.1.0", "edition": "portable", "url": "https://fixture.invalid/releases/gam.zip",
           "size": len(payload), "sha256": sha256(payload).hexdigest(),
           "runtime_manifest_sha256": "a"*64, "expires": "2027-01-01T00:00:00Z"}
    args = dict(public_key=key.public_key().public_bytes_raw(), current="1.0.0",
                edition="portable", permits=lambda url: url.startswith("https://fixture.invalid/releases/"),
                now=datetime(2026, 12, 25, tzinfo=timezone.utc))
    raw = canonical(doc)
    return doc, key, payload, args, raw, key.sign(raw)


def test_signed_update_verified_staged_and_retains_unverified_failure(tmp_path, release):
    doc, key, payload, args, raw, sig = release
    verified = verify_release(raw, sig, **args)
    path = stage_release(tmp_path, verified, **args, confirmed=True,
                         open_source=lambda *a, **k: BytesIO(payload))
    assert path.read_bytes() == payload
    assert (path.parent / "release.sig").read_bytes() == sig
    with pytest.raises(ValueError, match="descriptor changed"):
        stage_release(tmp_path, replace(verified, size=42), **args, confirmed=True,
                      open_source=lambda *a, **k: pytest.fail("network must not run"))
    with pytest.raises(ValueError, match="signed size and digest"):
        stage_release(tmp_path, verified, **args, confirmed=True,
                      open_source=lambda *a, **k: BytesIO(b"x"*len(payload)))
    assert len(list(tmp_path.glob("*/release.sig"))) == 1
    assert path.read_bytes() == payload


def test_signature_rollback_scope_expiry_and_edition_refuse(release):
    doc, key, payload, args, raw, sig = release
    with pytest.raises(ValueError, match="signature"):
        verify_release(raw.replace(b"1.1.0", b"1.2.0"), sig, **args)
    for field, value in (("version", "0.9.0"), ("edition", "standard"),
                         ("url", "https://other.invalid/gam.zip"),
                         ("expires", "2026-01-01T00:00:00Z"), ("size", True)):
        data = canonical(dict(doc, **{field:value}))
        with pytest.raises(ValueError):
            verify_release(data, key.sign(data), **args)
    with pytest.raises(ValueError):
        verify_release(raw, Ed25519PrivateKey.generate().sign(raw), **args)
    pretty = json.dumps(doc).encode()
    with pytest.raises(ValueError):
        verify_release(pretty, key.sign(pretty), **args)


def test_signed_update_unpack_checks_seal_and_rejects_game_data(tmp_path, release):
    import zipfile
    from game_archive_manager.core.portable_bootstrap import inventory
    from game_archive_manager.core.signed_updates import unpack_verified_update
    doc, key, _, args, _, _ = release
    package = tmp_path / "package"
    python = package / "app" / "python"
    site = package / "app" / "site"
    python.mkdir(parents=True)
    site.mkdir()
    (python / "python.exe").write_bytes(b"synthetic executable")
    (site / "fixture.py").write_bytes(b"synthetic code")
    from test_package_maintenance import version_fixture
    version_fixture(site, "1.1.0")
    (package / "GAM.exe").write_bytes(b"synthetic launcher")
    (package / "Launch-GAM.py").write_bytes(b"synthetic bootstrap")
    def bundle(extra=None, *, edition="portable", version="1.1.0", legacy=False):
        fields = {"format": 1, "source_sha": "a"*40,
                  "site": inventory(site), "python": inventory(python)}
        if not legacy:
            fields.update(format=2, edition=edition, version=version)
        manifest = canonical(fields)
        (package / "portable-manifest.json").write_bytes(manifest)
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            for f in package.rglob("*"):
                if f.is_file():
                    z.write(f, f.relative_to(package).as_posix())
            if extra:
                z.writestr(extra, b"game or unsafe location")
        data = buffer.getvalue()
        raw = canonical(dict(doc, size=len(data), sha256=sha256(data).hexdigest(),
                             runtime_manifest_sha256=sha256(manifest).hexdigest()))
        verified = verify_release(raw, key.sign(raw), **args)
        return stage_release(tmp_path, verified, **args, confirmed=True,
                             open_source=lambda *a, **k: BytesIO(data))

    candidate = unpack_verified_update(bundle(), **args)
    assert (candidate / "app" / "site" / "fixture.py").read_bytes() == b"synthetic code"
    for extra in ("GAM-data/library/master.sqlite3", "../escape", "app/site/CON.txt",
                  "app/site/fixture.py/child", "app/site/LPT1.tar", "app/site/evil?.txt"):
        with pytest.raises(ValueError):
            unpack_verified_update(bundle(extra), **args)
    assert not (tmp_path / "escape").exists()
    # Even a signed, internally sealed candidate must not silently switch
    # edition, downgrade, or repeatedly advertise a version it does not contain.
    for kwargs, message in (({"edition": "standard"}, "edition differs"),
                            ({"version": "1.0.0"}, "version differs"),
                            ({"legacy": True}, "versioned edition manifest")):
        with pytest.raises(ValueError, match=message):
            unpack_verified_update(bundle(**kwargs), **args)
    (site / "game_archive_manager" / "__init__.py").write_text('__version__ = "1.0.0"')
    with pytest.raises(ValueError, match="Runtime version"):
        unpack_verified_update(bundle(), **args)
    (site / "game_archive_manager" / "__init__.py").write_text('__version__ = "1.1.0"')
    metadata = site / "game_archive_manager-1.1.0.dist-info" / "METADATA"
    metadata.write_text("Name: game-archive-manager\nVersion: 1.0.0\n")
    with pytest.raises(ValueError, match="wheel metadata"):
        unpack_verified_update(bundle(), **args)
