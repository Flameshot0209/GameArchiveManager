"""Development-only durable archive review history, separate from the library.

An explicitly bound synthetic library and a freshly created sidecar are required.
Confirmations invoke a new bounded inventory and read the bound catalog, rather
than accepting a caller's claimed fresh snapshot. Injected providers remain
trusted test inputs; native observations are transient, not a filesystem lock.
No production activation, content verification, file removal or replacement.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import mkdtemp, mkstemp
from uuid import UUID, uuid4

from .archive_association_review import ArchiveReviewSession, ReviewPlan
from .archive_inventory import ArchiveInventory, InventoryScope, inventory_archives
from .archive_match_catalog import LibraryMatchCatalog, read_match_catalog
from .archive_matching import MatchCatalog, MatchTarget, PackageName, ScopedAlias, VersionName, _text
from .archive_path_evidence import LocatedArchiveEvidence
from .drive_identity import ArchiveLocation
from .persistent_drive_registry import _ordinary_path, _scope, _schema_rows, _now
from .windows_archive_inventory import inventory_windows_archives

_APP_ID = 0x47414D41
_PREFIX = "gam-association-fixture-"
_FILENAME = "archive_associations.sqlite3"
_SCHEMA = """
CREATE TABLE store_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
CREATE TABLE review_history (
    revision INTEGER PRIMARY KEY CHECK(revision>0),
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class AssociationStore:
    path: Path
    store_id: str
    scope: str
    fixture_root: Path
    library_path: Path
    library_identity: tuple[int, int]


@dataclass(frozen=True)
class AssociationEvidence:
    identity: tuple[str, str]
    size_bytes: int
    modified_token: str
    target: MatchTarget

    @classmethod
    def from_value(cls, value):
        return cls(*value)

    def value(self):
        return self.identity, self.size_bytes, self.modified_token, self.target


@dataclass(frozen=True)
class ReconciliationPlan:
    session_id: str
    location: ArchiveLocation
    previous: AssociationEvidence
    reason: str
    replacement: ReviewPlan | None

    @property
    def action(self):
        return "remove" if self.replacement is None else "replace"


@dataclass(frozen=True)
class SavedReview:
    revision: int
    plan: ReviewPlan | ReconciliationPlan
    recorded_at: str


@dataclass(frozen=True)
class AssociationPreview:
    previous_history: tuple[SavedReview, ...]
    plan: ReviewPlan | ReconciliationPlan

    @property
    def previous_revision(self):
        return len(self.previous_history)


@dataclass(frozen=True)
class AssociationResult:
    saved: SavedReview | None
    backup_path: Path | None


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only association storage opt-in required.")


def _file_identity(path):
    info = _ordinary_path(path).stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError("An ordinary, singly linked database file is required.")
    return info.st_dev, info.st_ino


def _json(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _identity(store):
    return _json([store.store_id, store.scope, str(store.path), str(store.fixture_root),
                  str(store.library_path), store.library_identity])


def _encode(plan):
    if type(plan) is ReconciliationPlan:
        return _json({
            "event": "reconciliation",
            "session_id": plan.session_id,
            "location": asdict(plan.location),
            "previous": asdict(plan.previous),
            "reason": plan.reason,
            "replacement": None if plan.replacement is None else json.loads(_encode(plan.replacement)),
        })
    return _json({
        "session_id": plan.session_id,
        "inventory": asdict(plan.inventory),
        "snapshot": asdict(plan.snapshot),
        "platform": plan.report.platform,
        "decisions": [asdict(d) for d in plan.decisions],
    })


def _decode(raw):
    """Rebuild and replay every historical decision; canonical JSON only."""
    try:
        data = json.loads(raw)
        if str(UUID(data["session_id"])) != data["session_id"]:
            raise ValueError("Invalid session ID.")
        if data.get("event") == "reconciliation":
            previous = data["previous"]
            target = previous["target"]
            old = AssociationEvidence(tuple(previous["identity"]), previous["size_bytes"],
                previous["modified_token"], MatchTarget(**{**target,
                    "member_version_ids": tuple(target["member_version_ids"])}))
            nested = data["replacement"]
            if nested is not None and (not isinstance(nested, dict) or "event" in nested):
                raise ValueError("Invalid nested replacement review.")
            replacement = None if nested is None else _decode(_json(nested))
            plan = ReconciliationPlan(data["session_id"], ArchiveLocation(**data["location"]),
                                      old, _text(data["reason"], "reconciliation reason").strip(), replacement)
            if (len(old.identity) != 2 or old.identity[0] != plan.location.volume_id
                    or any(not isinstance(v, str) or not v for v in old.identity)
                    or type(old.size_bytes) is not int or old.size_bytes < 0
                    or not isinstance(old.modified_token, str) or not old.modified_token):
                raise ValueError("Invalid prior association evidence.")
            _replacement_value(plan)
            if _encode(plan) != raw:
                raise ValueError("Noncanonical reconciliation.")
            return plan
        inv = data["inventory"]
        scope = InventoryScope(**{**inv["scope"], "extensions": tuple(inv["scope"]["extensions"])})
        if inv["complete"] is not True or inv["issues"] != []:
            raise ValueError("Incomplete historical inventory.")
        rows = tuple(LocatedArchiveEvidence(**{**r, "location": ArchiveLocation(**r["location"])})
                     for r in inv["candidates"])
        count = inv["entries_seen"]
        if (type(count) is not int or not len(rows) <= count <= scope.max_entries
                or len(rows) > scope.max_candidates):
            raise ValueError("Invalid historical inventory counts.")
        inventory = ArchiveInventory(scope, rows, (), count, True)
        snap = data["snapshot"]
        cat = snap["catalog"]
        if type(snap["aliases_available"]) is not bool or type(snap["packages_available"]) is not bool:
            raise ValueError("Invalid optional-module flags.")
        catalog = MatchCatalog(tuple(VersionName(**r) for r in cat["versions"]),
            tuple(ScopedAlias(**r) for r in cat["aliases"]),
            tuple(PackageName(**{**r, "member_version_ids": tuple(r["member_version_ids"])})
                  for r in cat["packages"]))
        snapshot = LibraryMatchCatalog(catalog, snap["aliases_available"], snap["packages_available"],
            tuple(snap["unversioned_game_ids"]), tuple(ScopedAlias(**r) for r in snap["unmatchable_aliases"]))
        session = ArchiveReviewSession(inventory, snapshot, platform=data["platform"])
        items = {i.match.archive.observed_path: i.match for i in session.items}
        seen = set()
        for decision in data["decisions"]:
            path, action, reason = decision["path"], decision["action"], decision["reason"]
            if path in seen:
                raise ValueError("Repeated historical decision.")
            seen.add(path)
            if action == "approve":
                targets = [s.target for s in items[path].suggestions
                           if _json(asdict(s.target)) == _json(decision["target"])]
                if len(targets) != 1:
                    raise ValueError("Historical approval does not match a suggestion.")
                session.approve(path, targets[0], reason=reason, confirmed=True)
            elif action == "manual_approve":
                targets = [target for target in session.manual_targets
                           if _json(asdict(target)) == _json(decision["target"])]
                if len(targets) != 1:
                    raise ValueError("Historical manual approval does not match the reviewed catalog.")
                session.approve_manual(path, targets[0], reason=reason, confirmed=True)
            elif action == "skip":
                session.skip(path, reason=reason)
            elif action == "defer":
                session.defer(path, reason=reason)
            else:
                raise ValueError("Unknown historical action.")
        plan = replace(session.preview(), session_id=data["session_id"])
        if not plan.decisions or _encode(plan) != raw:
            raise ValueError("Noncanonical or empty historical review.")
        return plan
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        raise ValueError("Invalid stored association review.") from exc


def _replacement_value(plan):
    if plan.replacement is None:
        return None
    review = plan.replacement
    if type(review) is not ReviewPlan or review.session_id != plan.session_id or len(review.approvals) != 1:
        raise ValueError("Replacement requires exactly one approved archive in the same review.")
    decision = review.approvals[0]
    row = next(m.archive for m in review.report.matches if m.archive.observed_path == decision.path)
    if row.location != plan.location:
        raise ValueError("Replacement must refer to the exact registered location.")
    value = (row.physical_identity_candidate, row.size_bytes, row.modified_token, decision.target)
    if value == plan.previous.value():
        raise ValueError("Replacement must change the registered evidence.")
    return value


def _collect(history):
    """Replay active registrations without erasing prior review history."""
    by_location = {}
    by_identity = {}

    def add(location, value):
        identity, size, token, target = value
        other = (size, token, target)
        if by_location.setdefault(location, value) != value:
            raise ValueError("Existing archive location conflicts; explicit reconciliation required.")
        if by_identity.setdefault(identity, other) != other:
            raise ValueError("Existing physical file conflicts; explicit reconciliation required.")

    for saved in history:
        plan = saved.plan
        if type(plan) is ReconciliationPlan:
            if by_location.get(plan.location) != plan.previous.value():
                raise ValueError("Previous active association does not match reconciliation.")
            value = _replacement_value(plan)
            del by_location[plan.location]
            by_identity = {v[0]: v[1:] for v in by_location.values()}
            if value is not None:
                add(plan.location, value)
            continue
        rows = {m.archive.observed_path: m.archive for m in plan.report.matches}
        for decision in plan.approvals:
            row = rows[decision.path]
            add(row.location, (row.physical_identity_candidate, row.size_bytes,
                               row.modified_token, decision.target))
    return by_location


class PersistentArchiveAssociations:
    """Isolated, append-only reviewed history with explicit confirmation."""

    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @classmethod
    def create(cls, fixture_root, library_path, scope, *, development_mode=False):
        _dev(development_mode)
        root = _ordinary_path(Path(fixture_root))
        library = _ordinary_path(Path(library_path))
        if not root.is_dir() or root not in library.parents:
            raise ValueError("Choose a library inside the explicit synthetic fixture root.")
        scope = _scope(scope)
        identity = _file_identity(library)
        read_match_catalog(library)
        if _file_identity(library) != identity:
            raise ValueError("Library identity changed.")
        folder = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve(strict=True)
        path = folder / _FILENAME
        store = AssociationStore(path, uuid4().hex, scope, root, library, identity)
        with path.open("xb"):
            pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO store_identity VALUES (1,?)", (_identity(store),))
        return cls.open(store, scope, development_mode=True)

    @classmethod
    def open(cls, store, scope, *, development_mode=False):
        _dev(development_mode)
        if (type(store) is not AssociationStore or _scope(scope) != store.scope
                or not isinstance(store.store_id, str) or not re.fullmatch("[0-9a-f]{32}", store.store_id)
                or any(not isinstance(p, Path) for p in (store.path, store.fixture_root, store.library_path))
                or store.path.name != _FILENAME or not store.path.parent.name.startswith(_PREFIX)
                or store.path.parent.parent != store.fixture_root
                or store.fixture_root not in store.library_path.parents
                or store.path.parent in store.library_path.parents):
            raise ValueError("Exact association store and matching scope required.")
        self = cls.__new__(cls)
        self.store = store
        self._file_id = _file_identity(store.path)
        self._closed = False
        self._issued = None
        self._session = None
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            self._schema = _schema_rows(db)
        self.history()
        return self

    def close(self):
        self._issued = self._session = None
        self._closed = True

    def _check(self):
        if self._closed:
            raise RuntimeError("Association store is closed.")
        if _file_identity(self.store.path) != self._file_id:
            raise ValueError("Association store file identity changed.")
        if _file_identity(self.store.library_path) != self.store.library_identity:
            raise ValueError("Bound library file identity changed.")

    def _connect(self, write=False):
        self._check()
        db = sqlite3.connect(self.store.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                             uri=True, timeout=5)
        try:
            if not write:
                db.execute("PRAGMA query_only=ON")
            self._check()
            return db
        except Exception:
            db.close()
            raise

    def _read(self, db):
        if (db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM store_identity").fetchall() != [(1, _identity(self.store))]):
            raise ValueError("Association store identity or schema does not match.")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Association store integrity check failed.")
        history = []
        sessions = set()
        for rev, raw, stamp in db.execute("SELECT * FROM review_history ORDER BY revision"):
            plan = _decode(raw)
            try:
                if datetime.fromisoformat(stamp).utcoffset() != timezone.utc.utcoffset(None):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid association review timestamp.") from exc
            if rev != len(history) + 1 or plan.session_id in sessions:
                raise ValueError("Invalid association review sequence.")
            sessions.add(plan.session_id)
            history.append(SavedReview(rev, plan, stamp))
        _collect(history)
        return tuple(history)

    def history(self):
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            return self._read(db)

    def registered_locations(self):
        """Active approved locations only, not current availability."""
        return tuple(_collect(self.history()))

    def preview(self, session):
        self._issued = self._session = None
        if type(session) is not ArchiveReviewSession:
            raise ValueError("Exact review session required.")
        history = self.history()
        plan = session.preview()
        if plan.decisions:
            _collect((*history, SavedReview(len(history) + 1, plan, "")))
        self._issued = AssociationPreview(history, plan)
        self._session = session
        return self._issued

    def preview_reconciliation(self, location, *, reason, replacement_session=None):
        """Preview one exact active location; no scans or writes.

        Removal unregisters only. Replacement uses one explicitly approved
        candidate at that location, and cannot silently change other aliases.
        """
        self._issued = self._session = None
        if type(location) is not ArchiveLocation:
            raise ValueError("Exact registered location required.")
        reason = _text(reason, "reconciliation reason").strip()
        history = self.history()
        active = _collect(history)
        if location not in active:
            raise ValueError("Location is not actively registered.")
        replacement = None
        if replacement_session is not None:
            if type(replacement_session) is not ArchiveReviewSession:
                raise ValueError("Exact replacement review session required.")
            replacement = replacement_session.preview()
        plan = ReconciliationPlan(str(uuid4()) if replacement is None else replacement.session_id,
                                  location, AssociationEvidence.from_value(active[location]), reason, replacement)
        _collect((*history, SavedReview(len(history) + 1, plan, "")))
        self._issued = AssociationPreview(history, plan)
        self._session = replacement_session
        return self._issued

    def confirm_reconciliation(self, preview, *, confirmed=False, view=None,
                               provider=None, inventory_authorized=False):
        """Append removal or replacement with validated backup and rollback.

        Removal needs no filesystem evidence and does not open any archive.
        Replacement independently refreshes the reviewed inventory and catalog.
        """
        if confirmed is not True:
            raise PermissionError("Explicit reconciliation confirmation required.")
        if (type(preview) is not AssociationPreview or preview is not self._issued
                or type(preview.plan) is not ReconciliationPlan):
            raise ValueError("Preview is not the current issued reconciliation.")
        plan = preview.plan
        replacement = plan.replacement
        if replacement is not None and inventory_authorized is not True:
            raise PermissionError("Explicit replacement inventory authorization required.")
        if replacement is None and (view is not None or provider is not None or inventory_authorized is not False):
            raise ValueError("Removal does not accept inventory requests.")
        with closing(self._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                history = self._read(db)
                if history != preview.previous_history:
                    raise ValueError("Association history changed; review again.")
                if any(r.plan.session_id == plan.session_id for r in history):
                    raise ValueError("Review session already recorded.")
                saved = SavedReview(len(history) + 1, plan, _now())
                _collect((*history, saved))
                if replacement is not None:
                    if self._catalog() != replacement.snapshot:
                        raise ValueError("Bound catalog evidence changed; review again.")
                    fresh = self._refresh(view, replacement.inventory.scope, provider)
                    if fresh != replacement.inventory or self._catalog() != replacement.snapshot:
                        raise ValueError("Inventory or catalog evidence changed; review again.")
                raw = _encode(plan)
                if _decode(raw) != plan:
                    raise ValueError("Reconciliation cannot be faithfully persisted.")
                backup = self._backup(history)
                if replacement is not None:
                    self._session.finalize(replacement, fresh_inventory=fresh,
                                           fresh_snapshot=self._catalog(), confirmed=True)
                db.execute("INSERT INTO review_history VALUES (?,?,?)", (saved.revision, raw, saved.recorded_at))
                if self._read(db) != (*history, saved):
                    raise ValueError("Unexpected association history after reconciliation.")
                self._check()
                db.commit()
                self._issued = self._session = None
                return AssociationResult(saved, backup)
            except Exception:
                db.rollback()
                raise

    def _backup(self, expected):
        fd, filename = mkstemp(prefix="pre_association.", suffix=".sqlite3", dir=self.store.path.parent)
        os.close(fd)
        path = Path(filename)
        with closing(self._connect()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            if self._read(check) != expected:
                raise ValueError("Association backup does not match reviewed history.")
        return path

    def _catalog(self):
        self._check()
        result = read_match_catalog(self.store.library_path)
        self._check()
        return result

    def _refresh(self, view, scope, provider):
        if provider is not None:
            return inventory_archives(view, scope, provider=provider, authorized=True)
        directory = _ordinary_path(Path(scope.directory))
        if (self.store.fixture_root not in directory.parents or not directory.is_dir()
                or directory == self.store.path.parent or self.store.path.parent in directory.parents
                or directory in self.store.library_path.parents or directory in self.store.path.parents):
            raise PermissionError("Native inventory must remain inside an isolated fixture subdirectory.")
        return inventory_windows_archives(view, scope, native_inventory_authorized=True)

    def confirm(self, preview, *, view, provider=None, inventory_authorized=False, confirmed=False):
        """Refresh independently, back up prior sidecar, append one review atomically.

        The library is read-only. No multi-resource transaction or protection
        from hostile concurrent mutation is claimed. On a failure after session
        finalization, start a new review; failed backup artifacts are retained.
        """
        if confirmed is not True or inventory_authorized is not True:
            raise PermissionError("Explicit save and inventory confirmation required.")
        if (type(preview) is not AssociationPreview or preview is not self._issued
                or type(preview.plan) is not ReviewPlan):
            raise ValueError("Preview is not the current issued association review.")
        with closing(self._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                history = self._read(db)
                if history != preview.previous_history:
                    raise ValueError("Association history changed; review again.")
                plan = preview.plan
                if self._catalog() != plan.snapshot:
                    raise ValueError("Bound catalog evidence changed; review again.")
                fresh = self._refresh(view, plan.inventory.scope, provider)
                if fresh != plan.inventory or self._catalog() != plan.snapshot:
                    raise ValueError("Inventory or catalog evidence changed; review again.")
                if not plan.decisions:
                    self._session.finalize(plan, fresh_inventory=fresh,
                                           fresh_snapshot=plan.snapshot, confirmed=True)
                    db.rollback()
                    self._issued = self._session = None
                    return AssociationResult(None, None)
                saved = SavedReview(len(history) + 1, plan, _now())
                if any(r.plan.session_id == plan.session_id for r in history):
                    raise ValueError("Review session already recorded.")
                _collect((*history, saved))
                raw = _encode(plan)
                if _decode(raw) != plan:
                    raise ValueError("Review cannot be faithfully persisted.")
                backup = self._backup(history)
                snapshot = self._catalog()
                self._session.finalize(plan, fresh_inventory=fresh, fresh_snapshot=snapshot, confirmed=True)
                db.execute("INSERT INTO review_history VALUES (?,?,?)", (saved.revision, raw, saved.recorded_at))
                if self._read(db) != (*history, saved):
                    raise ValueError("Unexpected association history after append.")
                self._check()
                db.commit()
                self._issued = self._session = None
                return AssociationResult(saved, backup)
            except Exception:
                db.rollback()
                raise
