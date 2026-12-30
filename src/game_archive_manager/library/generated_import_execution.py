"""Single-attempt generated import sandbox; never adopts an existing writable DB."""
from contextlib import closing, ExitStack
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Lock

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from .generated_import_review import GeneratedImportReviewStorage, _read_exact
from .import_execution import ImportExecutionDraft
from .pre_import_backup import BACKUP_FILENAME, PreImportBackup
from .generated_import_recovery import ImportRecoveryJournal, logical_digest

_TARGET = "import-target.sqlite3"
_MAX_ROWS = 2000


def _logical_snapshot(path):
    return logical_digest(path)


class _ScopedDraft(ImportExecutionDraft):
    def execute(self, *, confirmed=False):
        raise PermissionError("Use the exact generated sandbox's confirmed import action.")


class GeneratedImportExecution:
    """Own an independent mutable copy and one backup; execute once or retain evidence.

    The review's source stage and original database are immutable. The writer
    accepts only this exact registered scope, plan, decisions and target during
    its single active call. This is pilot isolation, not a filesystem lease.
    """

    def __init__(self, review, plan, *, confirmed=False, development_mode=False):
        if confirmed is not True or development_mode is not True:
            raise PermissionError("Explicit disposable import sandbox required.")
        if type(review) is not GeneratedImportReviewStorage:
            raise ValueError("Exact generated spreadsheet review required.")
        with review.placement.admission("import", confirmed=confirmed):
            self._initialize(review, plan)

    def _initialize(self, review, plan):
        stage = review.checked_stage(plan)
        if len(plan.rows) > _MAX_ROWS:
            raise ValueError("Generated import sandbox supports at most 2000 source rows.")
        self.review = review
        self.original_plan = plan
        self.plan = replace(deepcopy(plan), source_file=str(stage))
        self._sealed_plan = deepcopy(self.plan)
        self.original_source = Path(plan.source_file)
        self._logical_before = _logical_snapshot(review.snapshot)
        self.owned = RuntimeOwnedDirectory.create(review.placement.run, "gam-import-execution-",
                                                  confirmed=True, development_mode=True)
        self._files = {}
        self._draft = None
        self._active_choices = None
        self._attempted = False
        self._operation_lock = Lock()
        self.recovery_receipt = None
        self._closed = False
        self.retained_directory = None
        try:
            self.target, self._target_id = self.owned.create_file(_TARGET)
            self.backup_directory = self.owned.checked_directory()
            with closing(sqlite3.connect(review.snapshot.as_uri() + "?mode=ro", uri=True)) as src:
                src.execute("PRAGMA query_only=ON")
                self.owned.checked_file(_TARGET, self._target_id)
                with closing(sqlite3.connect(self.target.as_uri() + "?mode=rw", uri=True)) as dest:
                    src.backup(dest)
                    if dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                        raise ValueError("Generated import requires rollback-journal mode.")
            if _logical_snapshot(self.target) != self._logical_before:
                raise ValueError("Generated import target differs from its review snapshot.")
            self._target_digest = _read_exact(self.target, self._target_id)[2]
            self._files[_TARGET] = (self._target_id, self._target_digest)
            self._check_pristine()
        except BaseException:
            self._retain()
            raise

    def _retain(self):
        self.retained_directory = self.owned.path
        print(f"Retained generated import execution evidence: {self.retained_directory}", flush=True)

    def _checked_files(self):
        directory = self.owned.checked_directory()
        if set(directory.iterdir()) != {directory / name for name in self._files}:
            raise ValueError("Unfamiliar generated import execution evidence.")
        for name, (identity, digest) in self._files.items():
            if _read_exact(self.owned.checked_file(name, identity), identity)[2] != digest:
                raise ValueError("Generated import execution bytes changed.")
        return directory

    def _check_pristine(self):
        if self._closed or self.plan != self._sealed_plan:
            raise ValueError("Generated import sandbox or approved plan changed.")
        if self.review.checked_stage(self.original_plan) != Path(self.plan.source_file):
            raise ValueError("Generated import source stage changed.")
        self._checked_files()

    def create_draft(self, plan):
        if self._attempted or self._draft is not None or plan is not self.plan:
            raise ValueError("Exact single generated import draft required.")
        self._check_pristine()
        self._draft = _ScopedDraft(plan, database_path=self.target,
                                  backup_directory=self.backup_directory)
        return self._draft

    def _admit(self, plan, decisions, database_path, backup_directory, *, backup_path=None):
        """Checked by the shared transaction before and under its writer lock.

        A backup is registered only after semantic validation against the
        immutable pre-import database. No foreign or replaced artifact is adopted.
        """
        if (self._active_choices is None or self._closed or plan is not self.plan
                or tuple(decisions) != self._active_choices
                or Path(database_path) != self.target
                or Path(backup_directory) != self.backup_directory):
            raise PermissionError("Exact active generated import scope required.")
        if self.recovery_receipt is None:
            raise PermissionError("Generated import requires a durable independent intent receipt.")
        self.recovery_receipt.check()
        if backup_path is not None:
            expected = self.owned.file_path(BACKUP_FILENAME)
            if Path(backup_path) != expected or BACKUP_FILENAME in self._files:
                raise ValueError("Unexpected generated import backup.")
            info = expected.lstat()
            identity = (info.st_dev, info.st_ino)
            path = self.owned.checked_file(BACKUP_FILENAME, identity)
            before = _read_exact(path, identity)[2]
            if _logical_snapshot(path) != self._logical_before or _read_exact(path, identity)[2] != before:
                raise ValueError("Generated pre-import backup differs from reviewed library.")
            self._files[BACKUP_FILENAME] = (identity, before)
        self._check_pristine()
        if backup_path is not None:
            self.recovery_receipt.backup(identity, before)
        return self.original_source

    def _before_commit(self, plan, decisions, database_path, backup_directory, *, connection):
        """Recheck the external source and owned evidence while rollback is possible."""
        if (self._active_choices is None or self._closed or plan is not self.plan
                or tuple(decisions) != self._active_choices or self.plan != self._sealed_plan
                or Path(database_path) != self.target
                or Path(backup_directory) != self.backup_directory):
            raise PermissionError("Exact active generated import scope required.")
        self.review.checked_stage(self.original_plan)
        directory = self.owned.checked_directory()
        self.owned.checked_file(_TARGET, self._target_id)
        identity, digest = self._files[BACKUP_FILENAME]
        backup = self.owned.checked_file(BACKUP_FILENAME, identity)
        if _read_exact(backup, identity)[2] != digest:
            raise ValueError("Generated pre-import backup changed during execution.")
        # SQLite owns its transient rollback journal; never remove it ourselves.
        allowed = {self.target, backup, directory / (_TARGET + "-journal")}
        if set(directory.iterdir()) - allowed:
            raise ValueError("Unfamiliar generated import execution evidence.")
        self.recovery_receipt.ready(connection)

    def review_options(self, draft):
        if draft is not self._draft or draft is None:
            raise ValueError("Exact generated import draft required.")
        self._check_pristine()
        from .package_import_coordinator import prepare_package_approval
        from .cross_console_identity import plan_console_identities
        from .package_intelligence import HEADINGS
        packages = None
        if (self.plan.source_file.lower().endswith(".csv")
                and set(HEADINGS).issubset(self.plan.headers)):
            packages = prepare_package_approval(self.plan)
            if packages.conflicts:
                raise ValueError("Unresolved package source conflicts.")
            if not packages.report.proposals:
                packages = None
        # The package coordinator uses the source-only group planner. Show
        # precisely the same groups for the ordinary path and confirmation.
        return packages, plan_console_identities(self.plan)

    def execute(self, draft, *, confirmed=False, approve_packages=False, cross_console=False,
                resource_gate=None):
        from ..core.runtime_workload_gate import optional_workload_admission
        resource_gate = self.owned.run.require_workload_gate(resource_gate)
        with optional_workload_admission(self.owned.run.runtime, resource_gate, "import",
                                         development_mode=True, confirmed=confirmed):
            return self._execute_serialized(draft, confirmed=confirmed,
                                            approve_packages=approve_packages, cross_console=cross_console)

    def _execute_serialized(self, draft, *, confirmed, approve_packages, cross_console):
        if not self._operation_lock.acquire(blocking=False):
            raise ValueError("Generated import sandbox operation already active.")
        try:
            return self._execute_once(draft, confirmed=confirmed,
                                      approve_packages=approve_packages, cross_console=cross_console)
        finally:
            self._operation_lock.release()

    def _execute_once(self, draft, *, confirmed, approve_packages, cross_console):
        if confirmed is not True:
            raise PermissionError("Explicit disposable import confirmation required.")
        if type(approve_packages) is not bool or type(cross_console) is not bool:
            raise ValueError("Explicit import options required.")
        if self._attempted or self._closed or draft is not self._draft or draft is None:
            raise ValueError("Exact unused generated import draft required.")
        self._check_pristine()
        choices = draft.decisions()
        from .package_import_coordinator import prepare_package_approval, execute_package_aware_import
        from .transactional_import import execute_approved_import
        from .cross_console_identity import plan_console_identities, consolidate_in_transaction
        package_preview, groups = self.review_options(draft)
        if (package_preview is not None) != approve_packages:
            raise PermissionError("Explicit collection approval must match the reviewed source.")
        if bool(groups) != cross_console:
            raise PermissionError("Explicit cross-console consolidation approval required.")
        self._attempted = True
        self._active_choices = choices
        leases = ExitStack()
        try:
            self.recovery_receipt = ImportRecoveryJournal(
                self, choices, approve_packages=approve_packages, cross_console=cross_console, leases=leases)
            opts = dict(database_path=self.target, backup_directory=self.backup_directory,
                        generated_scope=self)
            packages = None
            if approve_packages:
                packages = execute_package_aware_import(self.plan, choices, **opts,
                            confirmed=True, approve_packages=True, development_mode=True)
                result = packages.games
            elif groups:
                merged = [0]
                def group_versions(db):
                    merged[0] = consolidate_in_transaction(db, self.plan, choices, groups)
                result = execute_approved_import(self.plan, choices, **opts,
                            in_transaction_extension=group_versions,
                            extension_will_write=lambda db: False)
                if merged[0]:
                    result = replace(result, created_games=result.created_games - merged[0],
                                     added_versions=result.added_versions + merged[0])
            else:
                result = execute_approved_import(self.plan, choices, **opts)
            # A checked backup has to exist for any write. A no-op must not
            # allocate an unrelated backup or alter the target.
            if result.backup_path is None:
                self._check_pristine()
            else:
                if (BACKUP_FILENAME not in self._files
                        or Path(result.backup_path) != self.owned.file_path(BACKUP_FILENAME)):
                    raise RuntimeError("Generated import completed without a tracked backup.")
                path = self.owned.checked_file(_TARGET, self._target_id)
                PreImportBackup._validate(path)
                self._files[_TARGET] = (self._target_id, _read_exact(path, self._target_id)[2])
                self._checked_files()
            self.review.checked_stage(self.original_plan)
            self.recovery_receipt.complete(self.target, self._target_id, no_op=result.backup_path is None)
            return result, packages
        except BaseException:
            # Do not infer rollback from an exception after commit; retain the
            # backup/target even when an integrity or freshness check fails.
            self._retain()
            raise
        finally:
            leases.close()
            self._active_choices = None

    def cleanup(self):
        if not self._operation_lock.acquire(blocking=False):
            # Do not remove a target or receipt while a writer is active.
            self._retain()
            return
        try:
            self._cleanup_locked()
        finally:
            self._operation_lock.release()

    def _cleanup_locked(self):
        if self._closed:
            return
        try:
            if self.retained_directory is not None:
                return
            with ExitStack() as leases:
                if self.recovery_receipt is not None:
                    leases.enter_context(self.recovery_receipt.cleanup_lease())
                self._checked_files()
                if self.recovery_receipt is not None:
                    self.recovery_receipt.begin_cleanup()
                for name, (identity, _) in tuple(self._files.items()):
                    self._checked_files()
                    self.owned.checked_file(name, identity).unlink()
                    del self._files[name]
                self.owned.checked_directory().rmdir()
                if self.recovery_receipt is not None:
                    self.recovery_receipt.finish_cleanup()
            if self.recovery_receipt is not None:
                self.recovery_receipt.remove_anchor_after_cleanup()
        except (OSError, ValueError, RuntimeError):
            self._retain()
        finally:
            self._closed = True

