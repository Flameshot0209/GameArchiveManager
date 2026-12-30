"""Confirmed live basic title editing for an explicit application-owned library.

The original transaction, stale-preview, backup and audit checks remain in the
existing editor service. Advanced copy/recovery operations are not silently
retargeted to the live database.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import sha256
import os
import json
import re
import sqlite3
from pathlib import Path
from uuid import uuid4

from ..core.application_layout import ApplicationLayout
from .pipeline_archive import _check_path


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def read_editor_receipt(layout):
    path = _check_path(layout.directory("library") / "title-editor-session.json", file=True)
    if path.stat().st_size > 2 * 1024**2:
        raise ValueError("Editor recovery receipt exceeds bounds")
    raw = path.read_bytes()
    doc = json.loads(raw.decode("ascii"))
    fields = {"format", "layout_id", "directory", "baseline", "published", "operations"}
    hex_digest = lambda value: isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
    if (type(doc) is not dict or set(doc) != fields or doc["format"] != 1
            or doc["layout_id"] != layout.layout_id or not isinstance(doc["directory"], str)
            or not re.fullmatch(r"title-backup-[0-9a-f]{32}", doc["directory"])
            or not hex_digest(doc["baseline"])
            or (doc["published"] is not None and not hex_digest(doc["published"]))
            or type(doc["operations"]) is not dict
            or any(not re.fullmatch(r"master_library\.pre_(transfer|merge|deletion|recovery|manual)\.[0-9a-f]{32}\.sqlite3", k)
                   or not hex_digest(v) for k,v in doc["operations"].items())):
        raise ValueError("Unrecognized application editor recovery receipt")
    return doc, sha256(raw).digest()


class ApplicationTitleStorage:
    def __init__(self, layout, *, session=None, resume=False):
        if (type(layout) is not ApplicationLayout
                or ApplicationLayout._open(layout.root, layout.mode, create=False) != layout):
            raise ValueError("Explicit application layout required")
        self.layout = layout
        if session is not None:
            from .acquisition_session import AcquisitionSession
            if type(session) is not AcquisitionSession or session.layout != layout:
                raise ValueError("Exact application acquisition session required")
        self.session = session
        self.database = _check_path(layout.library_database(), file=True)
        self.database_id = _identity(self.database)
        self._resume = resume is True
        if self._resume and session is None:
            raise ValueError("Persistent editor requires the application-owned acquisition session")
        self._receipt = layout.directory("library") / "title-editor-session.json"
        self._receipt_digest = None
        existing = None
        if self._resume and (self._receipt.exists() or self._receipt.is_symlink()):
            existing = self._read_receipt()
            self.backups = _check_path(layout.directory("library") / existing["directory"])
        else:
            self.backups = layout.directory("library") / f"title-backup-{uuid4().hex}"
            self.backups.mkdir()
        self.backup_id = _identity(self.backups)
        self.stages = {}
        self.published = None
        self.operations = {}
        self.operation_stage = None
        self._protected_versions = None
        self._protected_jobs = {}
        self._protected_artwork = {}
        self.baseline = None
        self._baseline_evidence = None
        if existing is not None:
            self._adopt_receipt(existing)

    def _read_receipt(self):
        doc, self._receipt_digest = read_editor_receipt(self.layout)
        return doc

    def _adopt_receipt(self, receipt):
        from .pre_import_backup import PreImportBackup
        def evidence(name, expected):
            path = _check_path(self.backups / name, file=True)
            identity = _identity(path)
            digest = self._fingerprint(path, identity)
            if digest.hex() != expected:
                raise ValueError("Original application recovery backup bytes changed")
            PreImportBackup._validate(path)
            if self._fingerprint(path, identity) != digest:
                raise ValueError("Recovery backup changed during validation")
            return path, identity, digest
        self.baseline, identity, digest = evidence("application-session-baseline.sqlite3", receipt["baseline"])
        self._baseline_evidence = (identity, digest)
        if receipt["published"] is not None:
            _, self.published, _ = evidence("master_library.pre_edit.sqlite3", receipt["published"])
        for name, expected in receipt["operations"].items():
            path, identity, digest = evidence(name, expected)
            self.operations[path] = (identity, digest)
        self._check_entries()

    def _persist_receipt(self):
        if not self._resume or self._baseline_evidence is None:
            return
        self._check_entries()
        doc = {"format": 1, "layout_id": self.layout.layout_id, "directory": self.backups.name,
               "baseline": self._baseline_evidence[1].hex(), "published": None,
               "operations": {path.name: digest.hex() for path, (_,digest) in self.operations.items()}}
        if self.published is not None:
            doc["published"] = self._fingerprint(
                self.backups / "master_library.pre_edit.sqlite3", self.published).hex()
        raw = (json.dumps(doc, sort_keys=True, ensure_ascii=True, separators=(",", ":"))+"\n").encode("ascii")
        if len(raw) > 2 * 1024**2:
            raise ValueError("Editor recovery receipt exceeds bounds; retained")
        if self._receipt_digest is None:
            with self._receipt.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            path = _check_path(self._receipt, file=True)
            if sha256(path.read_bytes()).digest() != self._receipt_digest:
                raise ValueError("Editor session receipt changed; retained")
            stage = path.parent / f".title-session-{uuid4().hex}.pending"
            with stage.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if sha256(_check_path(path, file=True).read_bytes()).digest() != self._receipt_digest:
                raise ValueError("Editor session receipt changed; retained")
            os.replace(stage,path)
        self._receipt_digest = sha256(raw).digest()

    def checked_target(self, database, backups):
        if (ApplicationLayout._open(self.layout.root, self.layout.mode, create=False) != self.layout
                or Path(database) != self.database or Path(backups) != self.backups
                or _identity(_check_path(self.database, file=True)) != self.database_id
                or _identity(_check_path(self.backups)) != self.backup_id):
            raise ValueError("Application title editor storage identity changed")
        return self.database

    def _target(self, path):
        self.checked_target(self.database, self.backups)
        if Path(path) != self.backups / "master_library.pre_edit.sqlite3":
            raise ValueError("Unexpected application title backup target")
        return Path(path)

    def _backup_file(self, path, identity):
        if path.parent != self.backups or _identity(_check_path(path, file=True)) != identity:
            raise ValueError("Application title backup identity changed")
        return path

    def _check_entries(self):
        self.checked_target(self.database, self.backups)
        if self._receipt_digest is not None:
            receipt=_check_path(self._receipt,file=True)
            if receipt.stat().st_size>2*1024**2 or sha256(receipt.read_bytes()).digest()!=self._receipt_digest:
                raise ValueError("Editor session receipt changed; retained")
        expected = {self._backup_file(path, identity) for path, identity in self.stages.items()}
        expected.update(self._backup_file(path, identity)
                        for path, (identity, _) in self.operations.items())
        if self.published is not None:
            expected.add(self._backup_file(self.backups / "master_library.pre_edit.sqlite3",
                                           self.published))
        if self._baseline_evidence is not None:
            expected.add(self._backup_file(self.baseline, self._baseline_evidence[0]))
        if set(self.backups.iterdir()) != expected:
            raise ValueError("Unfamiliar application title backup evidence; retained without changes")

    def _fingerprint(self, path, identity):
        self._backup_file(path, identity)
        digest = sha256()
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if ((before.st_dev, before.st_ino) != identity or before.st_nlink != 1
                    or before.st_size <= 0):
                raise ValueError("Invalid application title backup identity or size")
            count = 0
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                count += len(chunk)
                if count > before.st_size:
                    raise ValueError("Application title backup grew while reading")
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        current = self._backup_file(path, identity).stat()
        if (count != before.st_size or
                (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                or (after.st_size, after.st_mtime_ns) != (current.st_size, current.st_mtime_ns)):
            raise ValueError("Application title backup changed while reading")
        return digest.digest()

    def create_session_baseline(self):
        """Retain an independently validated, immutable session-start snapshot."""
        from .pre_import_backup import PreImportBackup
        if self.baseline is not None:
            return self.checked_baseline()
        path = self._create_stage(self.backups / "application-session-baseline.sqlite3")
        self.checked_stage(path)
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as source:
            source.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as target:
                source.backup(target)
        self.checked_stage(path)
        identity = self.stages[path]
        digest = self._fingerprint(path, identity)
        PreImportBackup._validate(path)
        if self._fingerprint(path, identity) != digest:
            raise ValueError("Application editor baseline changed during validation")
        self.baseline = path
        self._baseline_evidence = (self.stages.pop(path), digest)
        self._persist_receipt()
        return self.checked_baseline()

    def checked_baseline(self):
        self._check_entries()
        if self._baseline_evidence is None:
            raise ValueError("Application editor has no validated baseline")
        identity, digest = self._baseline_evidence
        if self._fingerprint(self.baseline, identity) != digest:
            raise ValueError("Application editor baseline bytes changed")
        return self.baseline

    def cleanup(self):
        # Never delete a live-edit backup or baseline on tab close.
        return None

    def _create_stage(self, path):
        self._check_entries()
        if self.stages:
            raise ValueError("An unfinished application title backup must be retained")
        with path.open("xb") as stream:
            info = os.fstat(stream.fileno())
        self.stages[path] = (info.st_dev, info.st_ino)
        self._check_entries()
        return path

    def create_backup_stage(self, path):
        self._target(path)
        return self._create_stage(self.backups / f".editor-{uuid4().hex}.pending")

    def checked_stage(self, stage):
        stage = Path(stage)
        self._check_entries()
        if stage not in self.stages:
            raise ValueError("Application title backup stage changed")
        return self._backup_file(stage, self.stages[stage])

    def publish_backup(self, stage, path):
        stage, path = self.checked_stage(stage), self._target(path)
        if self.operation_stage is not None:
            raise ValueError("Advanced operation backup cannot replace basic backup")
        identity = self.stages[stage]
        os.replace(stage, path)
        self.published = identity
        self.stages.pop(stage)
        self._check_entries()
        self._persist_receipt()

    @contextmanager
    def advanced_admission(self, *, allow_active=False):
        """Reserve both dispatch and artwork writes for the whole operation."""
        self.checked_advanced_target(self.database, self.backups)
        if self._protected_versions is not None:
            raise RuntimeError("An application title operation is already underway")
        if self.session is None:
            from .persistent_artwork_cache import _FILENAME
            if (self.layout.queue_database().exists()
                    or (self.layout.directory("queues") / "artwork.sqlite3").exists()
                    or (self.layout.artwork_directory() / _FILENAME).exists()):
                raise PermissionError("The application acquisition session must own advanced edits")
            self._protected_versions = set()
            try:
                yield
            finally:
                self._protected_versions = None
            return
        pipeline = self.session.pipeline
        artwork_pipeline = self.session.artwork_pipeline
        if self.session.archive_review_lock.locked():
            raise PermissionError("Finish existing archive verification before changing titles")
        with self.session.artwork_identity_lock, pipeline._active, artwork_pipeline._active:
            if not allow_active and (pipeline.worker_state() != "stopped" or getattr(pipeline, "_inflight", 0)):
                raise PermissionError("Stop acquisition after current work before advanced title edits")
            # The ledger writer reservation also excludes enqueue and retry,
            # even if called independently of the GUI.
            with (pipeline._transaction() as queue, artwork_pipeline._transaction() as artwork_queue,
                  closing(self.session.cache._connect(write=True)) as art):
                art.execute("BEGIN IMMEDIATE")
                try:
                    import json
                    self._protected_jobs = {}
                    self._protected_acquisition_rows = {}
                    for row in queue.execute("SELECT * FROM pipeline_jobs"):
                        vid,state,request = row["version_id"],row["state"],row["request"]
                        self._protected_jobs[vid]=state
                        self._protected_acquisition_rows[vid]=row
                        for member in (json.loads(request).get("package") or {}).get("members",[]):
                            self._protected_jobs[member["version_id"]]=state
                    self._artwork_queue_transaction = artwork_queue
                    self._protected_standalone = {vid for (vid,) in artwork_queue.execute(
                        "SELECT version_id FROM pipeline_jobs WHERE state IN ('pending','running')")}
                    self._protected_artwork = {
                        vid: self.session.cache._history(art, vid)[-1]
                        for (vid,) in art.execute("SELECT DISTINCT version_id FROM assignments")}
                    from .existing_archive import remembered
                    self._protected_versions = (set(self._protected_jobs) | self._protected_standalone
                                                | set(self._protected_artwork)) | {
                        row["version_id"] for row in remembered(self.session.digital)}
                    yield
                finally:
                    self._protected_versions = None
                    self._protected_jobs = {}
                    self._protected_acquisition_rows = {}
                    self._protected_standalone = set()
                    self._artwork_queue_transaction = None
                    self._protected_artwork = {}
                    art.rollback()

    def basic_rename_evidence(self, game_ids, *, remember_old_title):
        from dataclasses import asdict
        from .artwork_rename_evidence import matches_confirmed_rename
        from .local_artwork_cache import ArtworkVersion
        if self._protected_versions is None:
            raise PermissionError("Basic title identity change lacks dispatcher admission")
        evidence = []
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            for game_id in game_ids:
                for row in db.execute(
                    "SELECT v.id,v.game_id,g.title,v.platform,v.edition FROM game_versions v "
                    "JOIN games g ON g.id=v.game_id WHERE v.game_id=?", (game_id,)
                ):
                    version = ArtworkVersion(*row)
                    vid = version.version_id
                    if vid not in self._protected_versions:
                        continue
                    if (remember_old_title is not True or vid in self._protected_standalone
                            or self._protected_jobs.get(vid, "complete") != "complete"):
                        raise ValueError("Rename would change a queued or artwork-linked version identity; "
                                         "finish acquisition and retain the previous title as an alias")
                    assignment = self._protected_artwork.get(vid)
                    if assignment is not None:
                        self.session.cache.verify_assignment(assignment)
                        if matches_confirmed_rename(db, assignment, version):
                            evidence.append(asdict(assignment))
                        elif (assignment.version.game_id == version.game_id
                              or assignment.version.platform != version.platform
                              or assignment.version.edition != version.edition):
                            raise ValueError("Existing artwork identity needs manual review before rename")
                        # An earlier confirmed transfer may have left an exact
                        # historical cover under the prior owner. Keep it hidden
                        # rather than treating this rename as artwork approval.
        return evidence

    def cancel_pending_artwork_for_removal(self, version_ids):
        """Reserve only non-running standalone requests, retaining every ledger row."""
        if self._protected_versions is None:
            raise PermissionError("Artwork cancellation needs dispatcher admission")
        if self.session is None:
            return {}
        from .artwork_removal_recovery import CANCELLATION, STANDALONE_REQUEST
        cancelled = {}
        queue = self._artwork_queue_transaction
        for vid in sorted(set(version_ids)):
            if vid not in self._protected_standalone:
                continue
            job = queue.execute("SELECT job_id,stage,state,request,token FROM pipeline_jobs WHERE version_id=?",(vid,)).fetchone()
            if (job is None or job["stage"]!="artwork" or job["state"]!="pending"
                    or job["request"]!=STANDALONE_REQUEST or job["token"] is not None):
                raise ValueError("Finish active artwork retrieval before removing this version")
            if queue.execute("UPDATE pipeline_jobs SET state='failed',error=? WHERE job_id=? AND state='pending'",
                             (CANCELLATION,job["job_id"])).rowcount!=1:
                raise ValueError("Pending artwork request changed; retry removal")
            cancelled[vid]=job["job_id"]
        return cancelled

    def retained_artwork_evidence(self, version_ids):
        """Hash the complete immutable assignment chain while writers are reserved."""
        if self._protected_versions is None:
            raise PermissionError("Artwork history requires dispatcher admission")
        from dataclasses import asdict
        evidence = {}
        for vid in sorted(set(version_ids)):
            if vid in self._protected_artwork:
                history = self.session.cache.history(vid)
                if not history or history[-1] != self._protected_artwork[vid]:
                    raise ValueError("Artwork history changed during record review")
                for assignment in history:
                    self.session.cache.verify_assignment(assignment)
                raw = json.dumps([asdict(a) for a in history],sort_keys=True,ensure_ascii=True,separators=(",",":"))
                evidence[vid] = sha256(raw.encode("ascii")).hexdigest()
        return evidence

    def retained_acquisition_evidence(self, version_ids, catalog):
        if self._protected_versions is None:
            raise PermissionError("Acquisition history requires dispatcher admission")
        if self.session is None:
            return {}
        from .retained_acquisition_history import digest, validate_registration
        evidence = {}
        for vid in sorted(set(version_ids) & self._protected_jobs.keys()):
            row = self._protected_acquisition_rows.get(vid)
            if row is None or row["token"] is not None:
                raise ValueError("Finish or review queued or artwork-linked work before removing this version")
            job = self.session.pipeline._job(row)
            evidence[vid] = digest(job)
            validate_registration(catalog, job)
        return evidence

    def validate_projection(self, db, backup, *, archive_detach_ids=(), artwork_history=None,
                            restore_artwork_ids=(), cancelled_artwork=None, acquisition_history=None):
        """Compare stable external identities before the library transaction commits."""
        if self._protected_versions is None or not db.in_transaction:
            raise PermissionError("Advanced title operation lacks dispatcher admission")
        backup = self.checked_operation_backup(backup)
        if archive_detach_ids and self.session is not None:
            if self.session.profile_restart_required:
                raise ValueError("Restart to apply the saved acquisition profile before removing records")
            bound=set(self.session.releases)
            bound.update(m.version_id for release in self.session.package_releases for m in release.package_members)
            for vid in bound.intersection(archive_detach_ids):
                release = self.session.releases.get(vid)
                row = self._protected_acquisition_rows.get(vid)
                # An unchanged direct binding may remain as historical source
                # evidence for a completed independent job. Never orphan a
                # different active source or a shared package member.
                if (vid not in (acquisition_history or {}) or release is None
                        or release.package_members or row is None
                        or {k:v for k,v in json.loads(row["request"]).items() if k!="alternate_output"}
                           != self.session._request(release)):
                    raise ValueError("Remove the exact acquisition profile binding before removing this version")
        if archive_detach_ids or restore_artwork_ids:
            ids = tuple(archive_detach_ids) + tuple(restore_artwork_ids)
            if self.retained_artwork_evidence(ids) != (artwork_history or {}):
                raise ValueError("Retained artwork history differs from reviewed evidence")
        sql = ("SELECT v.game_id,g.title,v.platform,v.edition,v.is_preferred "
               "FROM game_versions v JOIN games g ON g.id=v.game_id WHERE v.id=?")
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as original:
            original.execute("PRAGMA query_only=ON")
            if archive_detach_ids:
                if self.retained_acquisition_evidence(archive_detach_ids,original)!=(acquisition_history or {}):
                    raise ValueError("Retained acquisition history differs from reviewed evidence")
            elif restore_artwork_ids:
                if self.retained_acquisition_evidence(restore_artwork_ids,db)!=(acquisition_history or {}):
                    raise ValueError("Retained acquisition history differs from reviewed evidence")
            def registered_rows(connection, vid):
                # Registration includes both immutable events and (when used)
                # the multi-file manifest. Never rewrite these as a side effect
                # of a title operation, even if the version projection is equal.
                result = {}
                for table in ("digital_records", "digital_events", "digital_file_manifests", "existing_archive_locations"):
                    if connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone():
                        result[table] = sorted(connection.execute(
                            f"SELECT * FROM {table} WHERE version_id=?", (vid,)
                        ).fetchall(), key=repr)
                return result
            for vid in self._protected_versions:
                before = original.execute(sql, (vid,)).fetchone()
                after = db.execute(sql, (vid,)).fetchone()
                if vid in archive_detach_ids:
                    if ((vid in self._protected_jobs and vid not in (acquisition_history or {}))
                            or (vid in self._protected_standalone and vid not in (cancelled_artwork or {}))):
                        raise ValueError("Finish or review queued or artwork-linked work before removing this version")
                    if vid in self._protected_artwork and vid not in (artwork_history or {}):
                        raise ValueError("Artwork history must remain intact before removing this version")
                    if before is None or after is not None or any(registered_rows(db,vid).values()):
                        raise ValueError("Archive removal did not precisely detach reviewed version evidence")
                    # The deletion service already checks the exact full database
                    # projection and retains original registration in its backup.
                    continue
                if vid in restore_artwork_ids and (vid in (artwork_history or {}) or vid in (acquisition_history or {})):
                    if ((vid in self._protected_jobs and vid not in (acquisition_history or {}))
                            or vid in self._protected_standalone or before is not None or after is None):
                        raise ValueError("Queued or changed artwork identity prevents restoration")
                    # The restoration service has already verified the original
                    # rows, their exact inverse, the backup and the audit.
                    continue
                if registered_rows(original, vid) != registered_rows(db, vid):
                    raise ValueError("Advanced edit would change existing archive registration evidence")
                if before == after:
                    continue
                if vid in self._protected_standalone and (
                        before is None or after is None or before[:4] != after[:4]):
                    raise ValueError("Finish queued artwork retrieval before changing this version identity")
                if (before is None or after is None or before[2:4] != after[2:4]
                        or self._protected_jobs.get(vid, "complete") != "complete"):
                    raise ValueError("Advanced edit would change a queued or artwork-linked version; "
                                     "its existing acquisition/artwork identity must be preserved")
                # A confirmed transfer/merge/recovery may correct ownership or
                # preference of a retained, idle version. Stable release identity
                # and original queue/digital evidence do not change. Artwork is
                # NOT reassigned: the cache hides owner/title mismatches until
                # the owner reviews and assigns a cover to the corrected version.
                assignment = self._protected_artwork.get(vid)
                if assignment is not None:
                    self.session.cache.verify_assignment(assignment)

    def checked_advanced_target(self, database, backups):
        target = self.checked_target(database, backups)
        self._check_entries()
        if self.stages:
            raise ValueError("An unfinished application title backup must be retained")
        if self.baseline is not None:
            self.checked_baseline()
        for path, (identity, digest) in self.operations.items():
            if self._fingerprint(path, identity) != digest:
                raise ValueError("Original application operation backup bytes changed")
        return target

    def create_operation_backup(self, operation):
        self.checked_advanced_target(self.database, self.backups)
        if operation not in {"transfer", "deletion", "recovery", "merge", "manual"}:
            raise ValueError("Unknown application title backup operation")
        path = self.backups / f"master_library.pre_{operation}.{uuid4().hex}.sqlite3"
        self.operation_stage = self._create_stage(path)
        return self.checked_stage(path)

    def operation_stage_fingerprint(self, path):
        path = self.checked_stage(path)
        if path != self.operation_stage:
            raise ValueError("Exclusive application operation backup required")
        return self._fingerprint(path, self.stages[path])

    def finalize_operation_backup(self, path, expected_digest):
        path = Path(path)
        digest = self.operation_stage_fingerprint(path)
        if digest != expected_digest:
            raise ValueError("Application operation backup changed since validation")
        self.operations[path] = (self.stages.pop(path), digest)
        self.operation_stage = None
        self._persist_receipt()
        return self.checked_operation_backup(path)

    def checked_operation_backup(self, path):
        path = Path(path)
        self._check_entries()
        if path not in self.operations:
            raise ValueError("Original application operation backup is not tracked")
        identity, digest = self.operations[path]
        if self._fingerprint(path, identity) != digest:
            raise ValueError("Original application operation backup bytes changed")
        return path

    def discard_stage(self, stage):
        stage = Path(stage)
        if stage not in self.stages:
            return
        try:
            self.checked_stage(stage)
            stage.unlink()
            self.stages.pop(stage)
            if self.operation_stage == stage:
                self.operation_stage = None
        except (OSError, ValueError):
            # Unknown or modified evidence remains intact.
            pass
