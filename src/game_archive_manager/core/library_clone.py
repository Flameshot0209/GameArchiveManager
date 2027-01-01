"""Closed application state cloning. Never copy executable code or game files.

The destination gets a new layout identity, exact catalog and cover history,
and validated title/import recovery backups. Machine-specific acquisition
profiles, queues, staging, managed binaries and cleanup tools are not cloned.
No live state is replaced: publish only a newly verified GAM-data directory.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .application_layout import ApplicationLayout
from .portable_bootstrap import check_path, _checked_stat, canonical, package_use_lock, inventory
from ..library.pre_import_backup import PreImportBackup
from ..library.application_title_storage import read_editor_receipt
from ..library.persistent_artwork_cache import _schema as artwork_schema, _validate_content
from ..library.local_artwork_cache import _ArtworkCache
from ..library.persistent_artwork_cache import _APP_ID as ARTWORK_ID, _FILENAME
from ..library.logical_game_merge_recovery import _check
from ..library.version_transfer_preview import _KNOWN_TABLES

_TITLE_DIR = re.compile(r"title-backup-[0-9a-f]{32}")
_IMPORT_DIR = re.compile(r"import-backup-[0-9a-f]{32}")
_TITLE_FILE = re.compile(r"master_library\.pre_(transfer|merge|deletion|recovery|manual|edit)(\.[0-9a-f]{32})?\.sqlite3")
_STATE = "GAM-data"


def _identity(path):
    info = check_path(path).stat()
    return info.st_dev, info.st_ino


def _digest(path):
    digest = sha256()
    with check_path(path, file=True).open("rb") as reader:
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _copy_exact(source, target, expected=None):
    source, before = _checked_stat(source, file=True)
    digest, count = sha256(), 0
    with source.open("rb") as reader, target.open("xb") as writer:
        opened = os.fstat(reader.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("Clone source file identity changed")
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            count += len(block)
            if count > before.st_size:
                raise ValueError("Clone source grew during copying")
            digest.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    _, after = _checked_stat(source, file=True)
    actual = digest.hexdigest()
    if (count != before.st_size or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            or expected is not None and actual != expected or _digest(target) != actual):
        raise ValueError("Clone file bytes changed or failed verification")
    return actual


def _no_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        sibling = path.with_name(path.name + suffix)
        if sibling.exists() or sibling.is_symlink():
            raise ValueError("Close GAM cleanly and resolve database recovery before cloning")


def _library(path):
    _no_sidecars(path)
    PreImportBackup._validate(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        _check(db)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"games", "game_versions", "digital_records", "digital_events", "physical_copies"}
        if not required <= tables or tables - _KNOWN_TABLES - {"sqlite_sequence", "migration_retained_sources"}:
            raise ValueError("Unrecognized application library schema")
        for kind, name in db.execute("SELECT type,name FROM sqlite_master WHERE type IN ('view','trigger')"):
            if kind != "trigger" or name not in {"gam_package_binding_no_update", "gam_package_binding_no_delete"}:
                raise ValueError("Unrecognized application library view or trigger")
        # A cloned database must not inherit authority to remove the original
        # files retained by a migration. Completed receipts are historical.
        if "migration_retained_sources" in tables:
            from ..library.migrated_source_cleanup import _row
            for (rid,) in db.execute("SELECT receipt_id FROM migration_retained_sources"):
                data, removed = _row(db, rid)
                if len(removed) != len(data["pairs"]):
                    raise ValueError("Resolve pending retained-original migration reviews before cloning")


def _artwork(path, layout_id, *, rebind=None):
    _no_sidecars(path)
    with closing(sqlite3.connect(path.as_uri() + ("?mode=ro&immutable=1" if rebind is None else "?mode=rw"),
                                 uri=True)) as db:
        if rebind is None:
            db.execute("PRAGMA query_only=ON")
        if (_ArtworkCache._schema_rows(db) != artwork_schema()
                or db.execute("PRAGMA application_id").fetchone() != (ARTWORK_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("SELECT * FROM store_identity").fetchall() != [(1, layout_id, layout_id)]):
            raise ValueError("Artwork store identity or schema is not the selected library")
        _validate_content(db)
        if rebind is not None:
            with db:
                if db.execute("UPDATE store_identity SET store_id=?,library_namespace=? WHERE singleton=1",
                              (rebind, rebind)).rowcount != 1:
                    raise ValueError("Clone artwork identity change failed")
            _validate_content(db)
            if db.execute("SELECT * FROM store_identity").fetchall() != [(1, rebind, rebind)]:
                raise ValueError("Clone artwork identity differs")


def _copy_recovery(source, target, *, merge=False):
    src, dst = source.directory("library"), target.directory("library")
    receipt_path = src / "title-editor-session.json"
    receipt = None
    if receipt_path.exists() or receipt_path.is_symlink():
        receipt, receipt_digest = read_editor_receipt(source)
    expected_active = {}
    if receipt is not None:
        expected_active = {"application-session-baseline.sqlite3": receipt["baseline"], **receipt["operations"]}
        if receipt["published"] is not None:
            expected_active["master_library.pre_edit.sqlite3"] = receipt["published"]
    found_active = False
    active_destination = None
    target_receipt = None
    if merge and (dst / receipt_path.name).exists():
        target_receipt, _ = read_editor_receipt(target)
    for entry in src.iterdir():
        title, imported = _TITLE_DIR.fullmatch(entry.name), _IMPORT_DIR.fullmatch(entry.name)
        if not (title or imported):
            continue
        check_path(entry)
        active = receipt is not None and entry.name == receipt["directory"]
        if active:
            found_active = True
            if {p.name for p in entry.iterdir()} != set(expected_active):
                raise ValueError("Active recovery backup directory has missing or unfamiliar content")
        out = dst / entry.name
        if merge and out.exists() and inventory(out) != inventory(entry):
            # A cloned editor session can have diverged backups in the same
            # directory. Preserve both complete snapshots without modifying
            # either baseline; the source operation files are tracked below.
            prefix = "title-backup-" if title else "import-backup-"
            tag = sha256(canonical([source.layout_id,entry.name,inventory(entry)])).hexdigest()[:32]
            out = dst / (prefix + tag)
        if out.exists():
            if not merge or inventory(out) != inventory(entry):
                raise ValueError("Recovery backup identity conflict; original retained")
        else:
            out.mkdir()
        if active:
            active_destination = out
        for item in entry.iterdir():
            allowed = (item.name == "master_library.pre_import.sqlite3" if imported else
                       item.name == "application-session-baseline.sqlite3" or _TITLE_FILE.fullmatch(item.name))
            if not allowed:
                raise ValueError("Unfamiliar recovery backup content; original retained")
            check_path(item, file=True)
            PreImportBackup._validate(item)
            _no_sidecars(item)
            copied = out / item.name
            expected = expected_active.get(item.name) if active else None
            if copied.exists():
                if not merge or _digest(item) != _digest(copied) or expected is not None and _digest(copied)!=expected:
                    raise ValueError("Recovery backup evidence differs")
            else:
                _copy_exact(item, copied, expected)
            PreImportBackup._validate(copied)
    if receipt is not None:
        if not found_active or sha256(check_path(receipt_path, file=True).read_bytes()).digest() != receipt_digest:
            raise ValueError("Source editor recovery receipt changed")
        receipt["layout_id"] = target.layout_id
        receipt["directory"] = active_destination.name
        destination_receipt = dst / receipt_path.name
        if target_receipt is not None:
            active_target = dst / target_receipt["directory"]
            for name,digest in receipt["operations"].items():
                copied = active_target / name
                if copied.exists():
                    if target_receipt["operations"].get(name)!=digest or _digest(copied)!=digest:
                        raise ValueError("Conflicting original title recovery backup")
                else:
                    _copy_exact(active_destination/name,copied,digest)
                target_receipt["operations"][name]=digest
            # Keep the target's baseline and original published recovery.
            receipt = target_receipt
            destination_receipt.unlink()  # private, unpublished staged copy
        with destination_receipt.open("xb") as stream:
            stream.write(canonical(receipt))
            stream.flush()
            os.fsync(stream.fileno())
        read_editor_receipt(target)


@dataclass
class StagedLibraryClone:
    target_parent: Path
    staging_parent: Path
    layout: ApplicationLayout
    parent_identity: tuple
    evidence: dict
    published: bool = False

    def publish(self):
        destination = self.target_parent / _STATE
        if self.published or _identity(self.target_parent) != self.parent_identity:
            raise ValueError("Clone destination identity changed")
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Existing application data is never overwritten by cloning")
        if ApplicationLayout._open(self.layout.root, self.layout.mode, create=False) != self.layout:
            raise ValueError("Staged clone layout changed")
        if inventory(self.layout.root) != self.evidence:
            raise ValueError("Staged clone content changed before publication")
        # On supported Windows systems rename refuses an existing destination.
        # The caller also holds the exclusive application-state lease.
        self.layout.root.rename(destination)
        self.published = True
        self.staging_parent.rmdir()
        return ApplicationLayout._open(destination, self.layout.mode, create=False)


@contextmanager
def stage_closed_library_clone(source_parent, source_mode, target_parent, target_mode, *, confirmed=False):
    """Stage a clone from a closed GAM installation into a fresh data destination.

    The source and target state leases remain held until the caller publishes
    or exits. Partial staging evidence is retained on failure; the destination
    GAM-data never becomes visible before complete validation.
    """
    if confirmed is not True:
        raise PermissionError("Explicit library clone confirmation required")
    if {source_mode, target_mode} != {"standard", "portable"}:
        raise ValueError("Choose opposite application editions")
    source_parent, target_parent = map(check_path, (source_parent, target_parent))
    if (source_parent == target_parent or source_parent in target_parent.parents
            or target_parent in source_parent.parents):
        raise ValueError("Source and clone destinations must be separate")
    with package_use_lock(source_parent, state=True), package_use_lock(target_parent, state=True):
        source = ApplicationLayout._open(source_parent / _STATE, source_mode, create=False)
        from .library_sync import require_no_pending_sync
        require_no_pending_sync(source)
        destination = target_parent / _STATE
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Existing application data is never overwritten by cloning")
        library = check_path(source.library_database(), file=True)
        _library(library)
        artwork = source.artwork_directory() / _FILENAME
        has_art = artwork.exists() or artwork.is_symlink()
        if has_art:
            check_path(artwork, file=True)
            _artwork(artwork, source.layout_id)
        identity = _identity(target_parent)
        staging = target_parent / (".gam-clone-" + uuid4().hex)
        staging.mkdir()
        transaction = None
        try:
            cloned = ApplicationLayout._open(staging / _STATE, target_mode, create=True)
            _copy_exact(library, cloned.library_database())
            _library(cloned.library_database())
            if has_art:
                art_target = cloned.artwork_directory() / artwork.name
                _copy_exact(artwork, art_target)
                _artwork(art_target, source.layout_id, rebind=cloned.layout_id)
                _artwork(art_target, cloned.layout_id)
            _copy_recovery(source, cloned)
            from .library_sync_baseline import record_clone_origin
            record_clone_origin(source, cloned)
            if ApplicationLayout._open(source.root, source.mode, create=False) != source:
                raise ValueError("Clone source layout changed")
            transaction = StagedLibraryClone(target_parent, staging, cloned, identity, inventory(cloned.root))
            yield transaction
        except Exception as exc:
            if staging.exists() and (transaction is None or not transaction.published):
                raise RuntimeError(f"Library clone was not published; staging retained at {staging}: {exc}") from exc
            raise


def install_with_portable_clone(source, data, package, install_target, install):
    """Stage the closed Portable library before installing; publish only on success."""
    source, package = map(check_path, (source, package))
    data, install_target = Path(data).absolute(), Path(install_target).absolute()
    for left, right in ((source, install_target), (package, data), (package, source),
                        (source, data), (data, install_target)):
        if left == right or left in right.parents or right in left.parents:
            raise ValueError("Installation, source and data paths must be separate")
    if install_target.exists() or install_target.is_symlink():
        raise FileExistsError('Installation destination must be new and unused')
    if not data.exists():
        check_path(data.parent)
        data.mkdir()
    if (data / _STATE).exists() or (data / _STATE).is_symlink():
        from .library_sync import pull_library
        pull_library(source,"portable",data,"standard",confirmed=True,merge=True,before_publish=install)
        return ApplicationLayout._open(data / _STATE,"standard",create=False)
    with stage_closed_library_clone(source, "portable", data, "standard", confirmed=True) as clone:
        install()
        try:
            return clone.publish()
        except Exception as exc:
            raise RuntimeError("Application installed, but library clone could not be published; "
                               "original library and staged data retained") from exc
