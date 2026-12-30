"""Explicitly confirmed atomic import of games AND source-backed collections.

Do not use this module for arbitrary sheets: the package structure must come
from the named columns in a CSV and its SHA256 must match the prepared plan.
The scanner never commits anything merely because a membership was found.
Only a final confirmed call writes to the designated SQLite development DB.

Compilations do not become fake logical games. Their source row gets an explicit
`skip` game-import decision, while the same confirmed transaction writes its
package membership and any missing member game records.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from uuid import uuid4
import json
import sqlite3

from .import_mapping import PreparedImport
from .import_provenance import prior_import
from .package_database import (_create_tables, _existing_schema_is_ours,
                               _proposal_conflicts, _resolve_member,
                               _norm, _verify_source, prepare_package_draft)
from .package_intelligence import PackageReport, analyze_prepared_import
from .transactional_import import (ImportDecision, ImportResult,
                                   _mark_imported_in_transaction,
                                   _validate_approvals, execute_approved_import)
from .package_source_bindings import (matches_source_bindings, matches_legacy_alias_members,
                                     save_source_binding, validate_binding_schema)


@dataclass(frozen=True)
class CoordinatedImportResult:
    games: ImportResult
    created_packages: int
    linked_members: int
    package_created_games: int
    package_added_versions: int
    package_imported_verified: int
    previously_imported_packages: int


@dataclass(frozen=True)
class PackageApprovalPreview:
    report: PackageReport
    collection_rows: tuple[int, ...]
    conflicts: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.conflicts and bool(self.report.proposals)


def prepare_package_approval(plan: PreparedImport) -> PackageApprovalPreview:
    """Read-only; rejects unsafe evidence instead of guessing at game titles."""
    if not isinstance(plan, PreparedImport):
        raise TypeError('Expected a prepared spreadsheet plan')
    if Path(plan.source_file).suffix.lower() != '.csv':
        raise ValueError('Package-integrated import currently supports CSV sources only')
    report = analyze_prepared_import(plan)
    conflicts = list(_proposal_conflicts(report))
    source_rows = {r.source_row for r in plan.rows}
    containers = set()
    for proposal in report.proposals:
        if proposal.evidence == 'explicit_column_c':
            containers.update(proposal.source_rows)
        elif proposal.evidence != 'repeated_column_i':
            conflicts.append('Unknown package evidence: ' + proposal.evidence)
        for r in proposal.source_rows:
            if r not in source_rows:
                conflicts.append('Unmapped source row ' + str(r))
    return PackageApprovalPreview(report, tuple(sorted(containers)), tuple(dict.fromkeys(conflicts)))


def _approved_rows(plan: PreparedImport, choices: tuple[ImportDecision, ...],
                   approval: PackageApprovalPreview) -> None:
    decisions = _validate_approvals(plan, choices)
    from .title_identity import title_key
    originals = {row.source_row: row for row in plan.rows}
    for number, decision in decisions.items():
        if decision.display_title is None:
            continue
        row = originals[number]
        if any(proposal.evidence == "explicit_column_c" and
               any(title_key(row.title_or_package, row.platform) ==
                   title_key(member.game_title, member.platform) and
                   row.platform.casefold() == member.platform.casefold()
                   for member in proposal.members)
               for proposal in approval.report.proposals):
            raise ValueError(
                f"Row {number} is referenced by an explicit multi-game collection. "
                "Rename that game's library title after import instead.")
    for source_row in approval.collection_rows:
        if decisions[source_row].action != 'skip':
            raise ValueError(f'Collection row {source_row} must be excluded as a single game; its package is imported separately')
    # A skipped source member must not be re-created behind the reviewer's back.
    for proposal in approval.report.proposals:
        if proposal.evidence == 'repeated_column_i':
            for source_row in proposal.source_rows:
                if decisions[source_row].action == 'skip':
                    raise ValueError(f'Skipped game row {source_row} cannot be automatically added through its collection')


def _existing_package_records(db: sqlite3.Connection, sha: str) -> dict[tuple[str,str],str]:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_packages'").fetchone() is None:
        return {}
    return {(name, platform): identifier for identifier,name,platform in db.execute(
        'SELECT id,package_name,platform FROM archive_packages WHERE source_sha256=?',(sha,))}


def _version_from_source_decision(db: sqlite3.Connection, source_sha: str,
                                  worksheet: str, source_row: int,
                                  expected_platform: str, *, existing_bound_member=False) -> str:
    """Respect the specific existing game/version chosen during human review."""
    found = prior_import(db, source_sha, worksheet, source_row)
    if found is None or _norm(found.platform_snapshot) != _norm(expected_platform):
        raise ValueError(f'Package source row {source_row} was not imported or has a different console')
    if found.moved and not existing_bound_member:
        raise ValueError(f'Package source row {source_row} has a transferred version; '
                         'package membership requires separate identity review')
    return found.version_id


def _matches_saved_package(db: sqlite3.Connection, proposal, identifier: str,
                           source_sha: str, worksheet: str) -> bool:
    """Check immutable saved source/version identity, never mutable display names."""
    bound = matches_source_bindings(db, proposal, identifier, source_sha, worksheet)
    if bound is False:
        return False
    if proposal.evidence == 'repeated_column_i':
        old = sorted(db.execute('''
            SELECT source_row,version_id FROM archive_package_members
            WHERE package_id=?''',(identifier,)).fetchall())
        expected = sorted((m.source_row,_version_from_source_decision(
            db,source_sha,worksheet,m.source_row,m.platform,
            existing_bound_member=(bound is True))) for m in proposal.members)
        return old == expected
    if bound is not None:
        return bound
    return matches_legacy_alias_members(db, proposal, identifier)


def _write_memberships(db: sqlite3.Connection, approval: PackageApprovalPreview,
                       source_sha: str, source_path: Path, worksheet: str,
                       *, development_mode: bool = False) -> tuple[int,int,int,int,int,int]:
    """Called only inside the existing game-import writer transaction."""
    if not _existing_schema_is_ours(db):
        raise RuntimeError('Unrecognized package tables; refusing to modify them')
    proposals = approval.report.proposals
    if _proposal_conflicts(approval.report):
        raise ValueError('Package source contains unresolved conflicts')
    existing = _existing_package_records(db, source_sha)
    expected = {(p.name,p.platform) for p in proposals}
    if existing:
        if set(existing) != expected:
            raise ValueError('Incomplete previous package import; manual reconciliation is required')
        for proposal in proposals:
            identifier = existing[(proposal.name,proposal.platform)]
            old = db.execute('SELECT evidence,storage_relationship,source_rows_json FROM archive_packages WHERE id=?',
                             (identifier,)).fetchone()
            if old != (proposal.evidence,proposal.storage_relationship,json.dumps(proposal.source_rows)):
                raise ValueError('Previous package provenance differs')
            if not _matches_saved_package(db, proposal, identifier, source_sha, worksheet):
                raise ValueError('Previous package membership differs')
        return (0,0,0,0,0,len(existing))

    _create_tables(db)
    created_games = added_versions = linked = verified = 0
    utc_now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    for proposal in proposals:
        pid = str(uuid4())
        db.execute('''INSERT INTO archive_packages
            (id,package_name,platform,evidence,storage_relationship,
             source_sha256,source_file,source_rows_json)
            VALUES(?,?,?,?,?,?,?,?)''',
            (pid,proposal.name,proposal.platform,proposal.evidence,
             proposal.storage_relationship,source_sha,str(source_path),json.dumps(proposal.source_rows)))
        for member in proposal.members:
            if proposal.evidence == 'repeated_column_i':
                # Every repeated-column-I child is also an import source row.
                # Reuse its explicitly approved version rather than performing
                # a second automatic title match and accidentally duplicating it.
                vid = _version_from_source_decision(db,source_sha,worksheet,
                                                    member.source_row,member.platform)
                match = None
            else:
                match = _resolve_member(db, proposal, member.game_title, member.source_row)
            if match is not None and match.action == 'manual_review':
                raise ValueError(f'Ambiguous logical game for {member.game_title}; no changes committed')
            if match is not None and match.action == 'create_game':
                game_id, vid = str(uuid4()), str(uuid4())
                db.execute('INSERT INTO games(id,title) VALUES (?,?)', (game_id,member.game_title))
                db.execute('''INSERT INTO game_versions(id,game_id,platform,is_preferred)
                              VALUES(?,?,?,1)''',(vid,game_id,member.platform))
                created_games += 1
            elif match is not None and match.action == 'add_version':
                vid = str(uuid4())
                db.execute('''INSERT INTO game_versions(id,game_id,platform,is_preferred)
                              VALUES(?,?,?,0)''',(vid,match.game_id,member.platform))
                added_versions += 1
            elif match is not None:
                vid = match.version_id
            if member.original_status.strip().casefold() in {'yes','verified','true','complete','completed','1'}:
                verified += int(_mark_imported_in_transaction(db,vid,utc_now))
            db.execute('''INSERT INTO archive_package_members(package_id,version_id,source_row,original_status)
                          VALUES(?,?,?,?)''',(pid,vid,member.source_row,member.original_status))
            save_source_binding(db, package_id=pid, version_id=vid,
                                source_sha256=source_sha, worksheet=worksheet,
                                member=member, development_mode=development_mode)
            linked += 1
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise ValueError('Package import caused foreign-key violations')
    return (len(proposals),linked,created_games,added_versions,verified,0)


def execute_package_aware_import(plan: PreparedImport,
                                 decisions: Iterable[ImportDecision], *,
                                 database_path: str | Path,
                                 backup_directory: str | Path,
                                 confirmed: bool = False,
                                 approve_packages: bool = False,
                                 development_mode: bool = False, generated_scope=None) -> CoordinatedImportResult:
    """Commit decisions and automatic collection links in ONE SQLite transaction.

    `approve_packages` is separate from `confirmed` to ensure the user knows
    source-backed collection memberships/children will be created. This function
    never deletes source downloads, game files or archived content.
    """
    if confirmed is not True or approve_packages is not True:
        raise PermissionError('Explicit confirmation of games AND package memberships is required')
    if type(development_mode) is not bool:
        raise TypeError('development_mode must be a boolean')
    choices = tuple(decisions)
    provenance = None
    if generated_scope is not None:
        from .generated_import_execution import GeneratedImportExecution
        if type(generated_scope) is not GeneratedImportExecution:
            raise PermissionError("Exact generated import scope required.")
        provenance = generated_scope._admit(plan, choices, database_path, backup_directory)
    from .cross_console_identity import plan_console_identities, consolidate_in_transaction
    # Source-only pairs are not merged until the user has approved every row
    # and the original transactional importer has inserted the game versions.
    cross_console_groups = plan_console_identities(plan)
    approval = prepare_package_approval(plan)
    if not approval.ready:
        raise ValueError('No safe package proposals; use ordinary import or correct the source')
    _approved_rows(plan, choices, approval)
    package_draft = prepare_package_draft(plan.source_file)
    if package_draft.report.proposals != approval.report.proposals:
        raise ValueError('Package source changed or differs from approved preview')
    if plan.source_sha256 != package_draft.source_sha256:
        raise ValueError('Prepared spreadsheet changed since review')
    result = None
    consolidated_versions = 0
    def preflight_extra(db):
        validate_binding_schema(db)
        if not _existing_schema_is_ours(db):
            raise RuntimeError('Unrecognized package tables')
        prior = _existing_package_records(db, plan.source_sha256)
        expected = {(p.name,p.platform) for p in approval.report.proposals}
        if not prior:
            return True
        if set(prior) != expected:
            raise ValueError('Partial earlier package import; manual review required')
        for p in approval.report.proposals:
            identifier = prior[(p.name,p.platform)]
            old = db.execute('SELECT evidence,storage_relationship,source_rows_json FROM archive_packages WHERE id=?',
                             (identifier,)).fetchone()
            if old != (p.evidence,p.storage_relationship,json.dumps(p.source_rows)):
                raise ValueError('Previously imported package changed')
            if not _matches_saved_package(db,p,identifier,plan.source_sha256,plan.worksheet):
                raise ValueError('Previously imported package membership changed')
        return False  # No new memberships: do NOT rotate the good backup.
    def post_import(db):
        nonlocal result, consolidated_versions
        _verify_source(package_draft)  # after backup, before writes
        result = _write_memberships(db, approval, plan.source_sha256,
                                    provenance if provenance is not None else Path(plan.source_file).resolve(),plan.worksheet,
                                    development_mode=development_mode)
        # Happens inside the SAME verified-backup transaction. An unexpected
        # title/console mismatch rolls back game records and package links.
        consolidated_versions = consolidate_in_transaction(db, plan, choices, cross_console_groups)
    games = execute_approved_import(
        plan, choices, database_path=database_path,
        backup_directory=backup_directory, in_transaction_extension=post_import,
        extension_will_write=preflight_extra, generated_scope=generated_scope)
    if consolidated_versions:
        games = replace(games,
            created_games=games.created_games - consolidated_versions,
            added_versions=games.added_versions + consolidated_versions)
    if result is None:
        # A fully repeated source is a validated no-op with no new backup.
        if games.backup_path is not None:
            raise RuntimeError('Package integration hook unexpectedly skipped')
        result = (0,0,0,0,0,len(approval.report.proposals))
    return CoordinatedImportResult(games, *result)
