"""Read-only review of *net* edits made in one disposable title-editor session.

Both inputs are independently opened in read-only/query-only SQLite mode. The
baseline is a second temporary copy created at sandbox launch, not the connected
original library; viewing this report cannot write, export or commit edits.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3

from .editor_rename import LibraryTitleEditor
from .title_aliases import read_aliases
from .title_identity import game_title_keys
from . import editor_storage as storage


@dataclass(frozen=True)
class SandboxChangeReport:
    renamed: tuple[str, ...]
    aliases_added: tuple[str, ...]
    kept_separate: tuple[str, ...]
    review_later: tuple[str, ...]
    operations: tuple[str, ...]
    transferred_versions: tuple[str, ...] = ()
    changed_preferences: tuple[str, ...] = ()
    reassigned_aliases: tuple[str, ...] = ()
    narrowed_aliases: tuple[str, ...] = ()
    retired_games: tuple[str, ...] = ()
    recovered_merges: tuple[str, ...] = ()
    deleted_games: tuple[str, ...] = ()
    deleted_versions: tuple[str, ...] = ()
    restored_deletions: tuple[str, ...] = ()
    retired_duplicate_versions: tuple[str, ...] = ()

    @property
    def change_count(self) -> int:
        """Net title/alias/decision/version changes, not number of confirmations."""
        return (len(self.renamed) + len(self.aliases_added) +
                len(self.kept_separate) + len(self.review_later) +
                len(self.transferred_versions) + len(self.changed_preferences) + len(self.reassigned_aliases) + len(self.narrowed_aliases) + len(self.retired_games) + len(self.deleted_games) + len(self.deleted_versions) + len(self.retired_duplicate_versions))

    def as_text(self) -> str:
        lines = [
            "DISPOSABLE SANDBOX — READ-ONLY CHANGE REVIEW",
            "Compared with the untouched temporary baseline from session start.",
            "No changes are saved to or replayed on the connected library.",
            "",
            f"Net changes: {self.change_count}  |  "
            f"Confirmed editor operations in this session: {len(self.operations)}",
        ]
        for title, entries in (
            ("Renamed logical games", self.renamed),
            ("New source-title aliases", self.aliases_added),
            ("New Keep Separate decisions", self.kept_separate),
            ("New Review Later decisions", self.review_later),
            ("Transferred console versions", self.transferred_versions),
            ("Changed preferred versions", self.changed_preferences),
            ("Reassigned source aliases", self.reassigned_aliases),
            ("Narrowed global aliases", self.narrowed_aliases),
            ("Retired logical games (confirmed merges)", self.retired_games),
            ("Deleted logical game records", self.deleted_games),
            ("Deleted console version records", self.deleted_versions),
            ("Retired duplicate console versions", self.retired_duplicate_versions),
        ):
            lines.extend(("", f"{title} ({len(entries)}):"))
            lines.extend(f"  • {entry}" for entry in entries)
            if not entries:
                lines.append("  None")
        if self.recovered_merges:
            lines.extend(("", "Reversed merges (history, not additional net changes):"))
            lines.extend(f"  • {entry}" for entry in self.recovered_merges)
        if self.restored_deletions:
            lines.extend(("", "Restored deletions (history, not additional net changes):"))
            lines.extend(f"  • {entry}" for entry in self.restored_deletions)
        if self.operations:
            lines.extend(("", "Confirmed operation history (for context, not a replay plan):"))
            lines.extend(f"  • {entry}" for entry in self.operations)
        if self.change_count == 0:
            lines.extend(("", "No net title or reconciliation changes to review. "
                          "No net version transfers or preference changes."))
        lines.extend((
            "",
            "This is an informational comparison, NOT a persistent write preview.",
            "Closing the sandbox discards the copy, its edits, and its backups.",
        ))
        return "\n".join(lines)


def _read_snapshot(path: Path) -> dict:
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("A sandbox comparison source must be an existing SQLite file.")

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    )) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        LibraryTitleEditor._check_schema(db)
        tables = {
            name: sql for name, sql in db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table'"
            ) if not name.startswith("sqlite_")
        }
        games = dict(db.execute("SELECT id,title FROM games"))
        game_schema = tuple(db.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='games' ORDER BY type,name"))
        versions = {row[0]: row[1:] for row in db.execute(
            "SELECT id,game_id,platform,edition,is_preferred FROM game_versions"
        )}
        version_schema = tuple(db.execute(
            "SELECT type,name,sql FROM sqlite_master "
            "WHERE tbl_name=\'game_versions\' ORDER BY type,name"
        ))
        aliases = frozenset(read_aliases(db))
        alias_rows = {row[0]: row for row in db.execute(
            'SELECT id,game_id,source_title,platform,created_at FROM game_title_aliases'
        )} if 'game_title_aliases' in tables else {}
        extension = storage.validate_extension(db)
        separated = {}
        deferred = {}
        audits = {}
        if extension:
            separated = {
                (left, right): (reason, created)
                for left, right, reason, created in db.execute(
                    "SELECT game_a,game_b,reason,created_at FROM gam_editor_separate"
                )
            }
            deferred = {entry.decision_id: entry for entry in storage.deferred(db)}
            audits = {
                row[0]: row[1:] for row in db.execute(
                    "SELECT id,operation,game_ids_json,before_json,after_json,created_at "
                    "FROM gam_editor_audit"
                )
            }

        # Versions have a separately checked, audit-reconciled contract below.
        # All other non-editor data must remain unchanged.
        protected = {}
        dependency_rows = {}
        for name, sql in tables.items():
            if name in {"games", "game_versions", "game_title_aliases", *storage.TABLE_SQL}:
                continue
            quoted = name.replace('"', '""')
            if name in {"physical_copies", "digital_records", "digital_events", "digital_file_manifests", "existing_archive_locations",
                        "archive_package_members", "gam_package_source_bindings", "spreadsheet_import_rows"}:
                cursor = db.execute(f'SELECT * FROM "{quoted}"')
                columns = [column[0] for column in cursor.description]
                dependency_rows[name] = tuple(dict(zip(columns, row)) for row in cursor)
            protected[name] = (sql, Counter(tuple(row) for row in db.execute(
                f'SELECT * FROM "{quoted}"'
            )))
        db.rollback()
    return {
        "games": games,
        "game_schema": game_schema,
        "versions": versions,
        "version_schema": version_schema,
        "aliases": aliases,
        "alias_rows": alias_rows,
        "separated": separated,
        "deferred": deferred,
        "audits": audits,
        "protected": protected,
        "dependency_rows": dependency_rows,
    }


def _version_changes(before: dict, after: dict):
    """Reconcile version changes and logical retirements from recorded audits.

    The audit is evidence of recorded operations, not an authorization or a
    cryptographic proof of authenticity. Do not trust it as a replay plan.
    """
    def refuse():
        raise ValueError("The sandbox contains version changes outside title-editor scope. "
                         "Confirmed transfer history or merge/recovery history or deletion/restoration history does not explain the version records.")

    original, actual = before["versions"], after["versions"]
    if (before["game_schema"] != after["game_schema"]
            or before["version_schema"] != after["version_schema"]):
        refuse()
    projected = dict(original)
    names = {**before["games"], **after["games"]}
    active = set(before["games"])
    retired = {}
    pending_merges = {}
    merge_operations = {}
    retired_duplicates = {}
    recovered = []
    pending_deletions = {}
    removed_games = {}
    removed_versions = {}
    restored_deletions = []
    version_states = {}
    seen_subjects = set()

    def preference(rows, gid):
        preferred = [vid for vid, row in rows.items() if row[0] == gid and row[3] == 1]
        return preferred[0] if len(preferred) == 1 else None

    new_audits = sorted(
        ((identifier, payload) for identifier, payload in after["audits"].items()
         if identifier not in before["audits"]),
        key=lambda item: (item[1][-1], item[0]),
    )
    # The narrow merge writer refuses any earlier audit involving its subjects.
    for _, (_, subjects, _, _, _) in before["audits"].items():
        try:
            pair = json.loads(subjects)
            if not isinstance(pair, list) or any(not isinstance(gid, str) for gid in pair):
                refuse()
            seen_subjects.update(pair)
        except (TypeError, ValueError):
            refuse()
    for identifier, (operation, subjects, old_json, new_json, _) in new_audits:
        try:
            pair = json.loads(subjects)
            if not isinstance(pair, list) or any(not isinstance(gid, str) for gid in pair):
                refuse()
            if operation == "restore_library_records":
                old, new = json.loads(old_json), json.loads(new_json)
                fields = {"deletion_audit_id", "original_backup_filename",
                          "recovery_backup_filename", "pre_recovery_state_token",
                          "games", "game_versions"}
                if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != fields or set(new) != fields:
                    refuse()
                if any(old[k] != new[k] for k in fields - {"games", "game_versions"}):
                    refuse()
                did = old["deletion_audit_id"]
                if did not in pending_deletions:
                    refuse()
                gid, deletion_old, deletion_new = pending_deletions[did]
                if pair != [gid]:
                    refuse()
                if (old["original_backup_filename"] != deletion_old["backup_filename"]
                        or not isinstance(old["recovery_backup_filename"], str)
                        or not re.fullmatch(r"master_library\.pre_recovery\.[0-9a-f]{32}\.sqlite3", old["recovery_backup_filename"])
                        or not isinstance(old["pre_recovery_state_token"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", old["pre_recovery_state_token"])):
                    refuse()
                for field in ("games", "game_versions"):
                    if json.dumps(old[field], sort_keys=True) != json.dumps(deletion_new[field], sort_keys=True) or json.dumps(new[field], sort_keys=True) != json.dumps(deletion_old[field], sort_keys=True):
                        refuse()
                if old["games"] != ([[gid, before["games"][gid]]] if gid in active else []):
                    refuse()
                if sorted(old["game_versions"]) != sorted(
                        [[vid, *row] for vid, row in projected.items() if row[0] == gid]):
                    refuse()
                kept = {r[0] for r in old["game_versions"]}
                for vid, *row in new["game_versions"]:
                    if vid not in kept:
                        if vid in projected or vid not in removed_versions:
                            refuse()
                        del removed_versions[vid]
                    projected[vid] = tuple(row)
                if not old["games"]:
                    if gid not in removed_games:
                        refuse()
                    del removed_games[gid]
                    active.add(gid)
                del pending_deletions[did]
                restored_deletions.append(f"{before['games'][gid]!r} [game ID: {gid}]; "
                                          f"deletion audit {did}; restoration audit {identifier}")
                continue
            for did, (gid, _, _) in tuple(pending_deletions.items()):
                if gid in pair:
                    del pending_deletions[did]
            if operation == "delete_library_records":
                if len(pair) != 1 or pair[0] not in active or pair[0] in seen_subjects:
                    refuse()
                gid = pair[0]
                old, new = json.loads(old_json), json.loads(new_json)
                fields = {"game_id", "version_id", "replacement_preferred_version_id",
                          "pre_deletion_state_token", "backup_filename", "games", "game_versions"}
                if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != fields or set(new) != fields:
                    refuse()
                if old["game_id"] != gid or any(old[k] != new[k] for k in fields - {"games", "game_versions"}):
                    refuse()
                if (not isinstance(old["pre_deletion_state_token"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", old["pre_deletion_state_token"])
                        or not isinstance(old["backup_filename"], str)
                        or not re.fullmatch(r"master_library\.pre_deletion\.[0-9a-f]{32}\.sqlite3", old["backup_filename"])):
                    refuse()
                versions = sorted([[vid, *row] for vid, row in projected.items() if row[0] == gid], key=lambda row: repr(tuple(row)))
                if (old["games"] != [[gid, before["games"][gid]]]
                        or json.dumps(old["game_versions"]) != json.dumps(versions)
                        or preference(projected, gid) is None):
                    refuse()
                # Deletion policy blocks all original attachments and history,
                # even on retained versions. Protected data remains unchanged.
                if (any(row[0] == gid for row in before["aliases"])
                        or any(gid in subjects for subjects in before["separated"])
                        or any(gid in entry.game_ids for entry in before["deferred"].values())):
                    refuse()
                vids = {row[0] for row in versions}
                for table, columns in before["dependency_rows"].items():
                    for row in columns:
                        if row.get("game_id") == gid or row.get("version_id") in vids:
                            refuse()
                vid, replacement = old["version_id"], old["replacement_preferred_version_id"]
                if vid is None:
                    if replacement is not None or new["games"] != []:
                        refuse()
                    remaining = []
                else:
                    if not isinstance(vid, str) or vid not in vids or len(versions) < 2 or new["games"] != old["games"]:
                        refuse()
                    remaining = [row[:] for row in versions if row[0] != vid]
                    if projected[vid][3]:
                        if not isinstance(replacement, str) or replacement not in {row[0] for row in remaining}:
                            refuse()
                        for row in remaining:
                            row[4] = int(row[0] == replacement)
                    elif replacement is not None:
                        refuse()
                    if game_title_keys(before["games"][gid], [r[2] for r in versions]) != game_title_keys(
                            before["games"][gid], [r[2] for r in remaining]):
                        refuse()
                remaining.sort(key=lambda row: repr(tuple(row)))
                if json.dumps(new["game_versions"]) != json.dumps(remaining):
                    refuse()
                for version in vids:
                    if version not in {row[0] for row in remaining}:
                        platform, edition = projected[version][1:3]
                        removed_versions[version] = f"{before['games'][gid]!r} — {platform}{' / ' + edition if edition else ''} [version ID: {version}] [audit ID: {identifier}]"
                        del projected[version]
                for version, *row in remaining:
                    projected[version] = tuple(row)
                if vid is None:
                    active.remove(gid)
                    removed_games[gid] = f"{before['games'][gid]!r} [game ID: {gid}] [audit ID: {identifier}]"
                pending_deletions[identifier] = (gid, old, new)
                seen_subjects.add(gid)
                continue
            if operation in {"recover_logical_game_merge", "recover_duplicate_version_merge", "recover_distinct_edition_merge"}:
                duplicate = operation == "recover_duplicate_version_merge"
                old, new = json.loads(old_json), json.loads(new_json)
                fields = {"merge_audit_id", "original_backup_filename",
                          "recovery_backup_filename", "pre_recovery_state_token",
                          "games", "game_versions"}
                if duplicate:
                    fields.add("restored_version_ids")
                if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != fields or set(new) != fields:
                    refuse()
                if any(json.dumps(old[k], sort_keys=True) != json.dumps(new[k], sort_keys=True) for k in fields - {"games", "game_versions"}):
                    refuse()
                mid = old["merge_audit_id"]
                expected_operation = {
                    "recover_logical_game_merge": "merge_logical_games",
                    "recover_duplicate_version_merge": "merge_duplicate_versions",
                    "recover_distinct_edition_merge": "merge_distinct_editions",
                }[operation]
                if mid not in pending_merges or merge_operations.get(mid) != expected_operation:
                    refuse()
                original_pair, merge_old, merge_new = pending_merges[mid]
                if duplicate != ("retired_version_ids" in merge_old):
                    refuse()
                if pair != original_pair:
                    refuse()
                source, survivor = pair
                if source in active or survivor not in active or source not in retired:
                    refuse()
                if (old["original_backup_filename"] != merge_old["backup_filename"]
                        or not isinstance(old["recovery_backup_filename"], str)
                        or not re.fullmatch(r"master_library\.pre_recovery\.[0-9a-f]{32}\.sqlite3", old["recovery_backup_filename"])
                        or not isinstance(old["pre_recovery_state_token"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", old["pre_recovery_state_token"])):
                    refuse()
                # Only a same-session, exact inverse is supported. The audit is
                # descriptive evidence, not a replacement for backup validation.
                for field in ("games", "game_versions"):
                    if (json.dumps(old[field], sort_keys=True) != json.dumps(merge_new[field], sort_keys=True)
                            or json.dumps(new[field], sort_keys=True) != json.dumps(merge_old[field], sort_keys=True)):
                        refuse()
                if sorted(old["game_versions"]) != sorted(
                        [[vid, *row] for vid, row in projected.items() if row[0] in pair]):
                    refuse()
                if duplicate:
                    if old["restored_version_ids"] != merge_old["retired_version_ids"]:
                        refuse()
                    for vid in old["restored_version_ids"]:
                        if vid in projected or vid not in retired_duplicates:
                            refuse()
                        del retired_duplicates[vid]
                for vid, *row in new["game_versions"]:
                    projected[vid] = tuple(row)
                active.add(source)
                del retired[source]
                del pending_merges[mid]
                recovered.append(f"{before['games'][source]!r} [restored game ID: {source}]; "
                                 f"merge audit {mid}; recovery audit {identifier}")
                continue
            # Later operations involving either game block the narrow inverse.
            for mid, (subjects_at_merge, _, _) in tuple(pending_merges.items()):
                if set(pair) & set(subjects_at_merge):
                    del pending_merges[mid]
            if operation in {"merge_logical_games", "merge_duplicate_versions", "merge_distinct_editions"}:
                duplicate = operation == "merge_duplicate_versions"
                if len(pair) != 2 or pair[0] == pair[1] or not set(pair) <= active or set(pair) & seen_subjects:
                    refuse()
                source, survivor = pair
                old, new = json.loads(old_json), json.loads(new_json)
                fields = {"retired_game_id", "survivor_game_id", "pre_merge_state_token",
                          "backup_filename", "games", "game_versions"}
                if duplicate:
                    fields.update({"retained_choices", "retired_version_ids", "preferred_version_id"})
                if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != fields or set(new) != fields:
                    refuse()
                metadata = fields - {"games", "game_versions"}
                if any(old[k] != new[k] for k in metadata) or old["retired_game_id"] != source or old["survivor_game_id"] != survivor:
                    refuse()
                if (not isinstance(old["pre_merge_state_token"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", old["pre_merge_state_token"])
                        or not isinstance(old["backup_filename"], str)
                        or not re.fullmatch(r"master_library\.pre_merge\.[0-9a-f]{32}\.sqlite3", old["backup_filename"])):
                    refuse()
                old_games = sorted([[gid, before["games"][gid]] for gid in pair])
                old_versions = sorted([[vid, *row] for vid, row in projected.items() if row[0] in pair])
                if sorted(old["games"]) != old_games or sorted(old["game_versions"]) != old_versions:
                    refuse()
                if any(len(row) != 5 or type(row[4]) is not int or row[4] not in (0, 1) for row in old["game_versions"]):
                    refuse()
                if any(preference(projected, gid) is None for gid in pair):
                    refuse()
                norm = lambda value: " ".join(value.casefold().split())
                scopes = [row[2] for row in old_versions]
                retiring = set()
                if duplicate:
                    groups = {}
                    for row in old_versions:
                        groups.setdefault(norm(row[2]), []).append(row)
                    overlaps = {key: rows for key, rows in groups.items() if len(rows) > 1}
                    choices = old["retained_choices"]
                    if (not overlaps or not isinstance(choices, list)
                            or any(not isinstance(c, list) or len(c) != 2
                                   or any(not isinstance(x, str) or not x for x in c) for c in choices)
                            or choices != sorted(choices) or len(choices) != len(overlaps)
                            or {c[0] for c in choices} != set(overlaps)):
                        refuse()
                    for key, keep in choices:
                        rows = overlaps[key]
                        if (len(rows) != 2 or {r[1] for r in rows} != set(pair)
                                or len({norm(r[3]) for r in rows}) != 1
                                or keep not in {r[0] for r in rows}):
                            refuse()
                        retiring.update(r[0] for r in rows if r[0] != keep)
                    if old["retired_version_ids"] != sorted(retiring):
                        refuse()
                    for table, records in before["dependency_rows"].items():
                        for row in records:
                            if row.get("version_id") in retiring or (
                                    table in {"archive_package_members", "gam_package_source_bindings", "spreadsheet_import_rows"}
                                    and (row.get("game_id") in pair or row.get("version_id") in {r[0] for r in old_versions})):
                                refuse()
                elif operation == "merge_distinct_editions":
                    groups = {}
                    for row in old_versions:
                        groups.setdefault(norm(row[2]), []).append(row)
                    overlaps = [rows for rows in groups.values() if len(rows) > 1]
                    if not overlaps:
                        refuse()
                    for rows in overlaps:
                        labels = [norm(row[3]) for row in rows]
                        if (not all(labels) or len(set(labels)) != len(labels)
                                or {row[1] for row in rows} != set(pair)):
                            refuse()
                    for table, records in before["dependency_rows"].items():
                        if table in {"archive_package_members", "gam_package_source_bindings", "spreadsheet_import_rows"}:
                            if any(row.get("game_id") in pair or row.get("version_id") in {r[0] for r in old_versions}
                                   for row in records):
                                refuse()
                elif len({norm(p) for p in scopes}) != len(scopes):
                    refuse()
                keys = game_title_keys(before["games"][survivor], scopes)
                if (norm(before["games"][source]) != norm(before["games"][survivor])
                        or any(game_title_keys(before["games"][gid],
                                              [row[2] for row in old_versions if row[1] == gid]) != keys for gid in pair)):
                    refuse()
                if any(row[0] in pair for row in before["aliases"]):
                    refuse()
                if any(set(pair) & set(subjects) for subjects in before["separated"]):
                    refuse()
                if any(set(pair) & set(entry.game_ids) for entry in before["deferred"].values()):
                    refuse()
                if any(len(row) != 5 or type(row[4]) is not int or row[4] not in (0, 1) for row in new["game_versions"]):
                    refuse()
                chosen = [row[0] for row in new["game_versions"] if row[4] == 1]
                if len(chosen) != 1 or chosen[0] not in {row[0] for row in old_versions}:
                    refuse()
                if chosen[0] in retiring or (duplicate and chosen[0] != old["preferred_version_id"]):
                    refuse()
                intended = sorted([[vid, survivor, platform, edition, int(vid == chosen[0])]
                                   for vid, _, platform, edition, _ in old_versions if vid not in retiring])
                if duplicate and game_title_keys(before["games"][survivor], [r[2] for r in intended]) != keys:
                    refuse()
                if (new["games"] != [[survivor, before["games"][survivor]]]
                        or sorted(new["game_versions"]) != intended):
                    refuse()
                for vid in sorted(retiring):
                    gid, platform, edition, _ = projected.pop(vid)
                    retired_duplicates[vid] = f"{before['games'][gid]!r} — {platform} / {edition or '(unspecified edition)'} [version ID: {vid}] [audit ID: {identifier}]"
                for vid, *row in intended:
                    projected[vid] = tuple(row)
                active.remove(source)
                retired[source] = (f"{before['games'][source]!r} [game ID: {source}] → "
                                   f"{before['games'][survivor]!r} [surviving ID: {survivor}] "
                                   f"[audit ID: {identifier}]")
                pending_merges[identifier] = (pair, old, new)
                merge_operations[identifier] = operation
                seen_subjects.update(pair)
                continue
            if not set(pair) <= active:
                refuse()
            seen_subjects.update(pair)
            if operation != "transfer_version":
                continue
            version_states[identifier] = dict(projected)
            old, new = json.loads(old_json), json.loads(new_json)
            if not isinstance(pair, list) or len(pair) != 2:
                refuse()
            source, destination = pair
            if source == destination or source not in active or destination not in active:
                refuse()
            fields = {"version_id", "platform", "edition", "owner_game_id",
                      "source_preferred", "destination_preferred"}
            if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != fields or set(new) != fields:
                refuse()
            vid = old["version_id"]
            if vid not in projected or new["version_id"] != vid:
                refuse()
            gid, platform, edition, preferred = projected[vid]
            if (gid != source or old["owner_game_id"] != source
                    or new["owner_game_id"] != destination
                    or old["platform"] != platform or new["platform"] != platform
                    or old["edition"] != edition or new["edition"] != edition):
                refuse()
            prior_source = preference(projected, source)
            prior_destination = preference(projected, destination)
            if (prior_source is None or prior_destination is None
                    or old["source_preferred"] != prior_source
                    or old["destination_preferred"] != prior_destination
                    or new["destination_preferred"] != prior_destination):
                refuse()
            replacement = new["source_preferred"]
            if preferred:
                if (replacement == vid or replacement not in projected
                        or projected[replacement][0] != source):
                    refuse()
            elif replacement != prior_source:
                refuse()
            if any(row[0] == destination and
                   " ".join(row[1].casefold().split()) == " ".join(platform.casefold().split())
                   for row in projected.values()):
                refuse()
            projected[vid] = (destination, platform, edition, 0)
            if preferred:
                projected[replacement] = (*projected[replacement][:3], 1)
            if (preference(projected, source) != replacement
                    or preference(projected, destination) != prior_destination):
                refuse()
        except (TypeError, KeyError, IndexError, AttributeError, json.JSONDecodeError):
            refuse()
    if active != set(after["games"]):
        raise ValueError("Logical game IDs changed without matching merge evidence; refusing incomplete comparison.")
    if projected != actual:
        refuse()

    transfers = tuple(
        f"{actual[vid][1]}{' / ' + actual[vid][2] if actual[vid][2] else ''} "
        f"[version ID: {vid}]: {names[original[vid][0]]!r} "
        f"[{original[vid][0]}] → {names[actual[vid][0]]!r} [{actual[vid][0]}]"
        for vid in sorted(actual) if original[vid][0] != actual[vid][0]
    )
    def preferred_label(rows, vid):
        return f"{rows[vid][1]} [version ID: {vid}]" if vid is not None else "none"
    preferences = tuple(
        f"{names[gid]!r} [game ID: {gid}]: "
        f"{preferred_label(original, preference(original, gid))} → "
        f"{preferred_label(actual, preference(actual, gid))}"
        for gid in sorted(active)
        if preference(original, gid) != preference(actual, gid)
    )
    return (transfers, preferences, tuple(retired.values()), version_states, tuple(recovered),
            tuple(removed_games.values()), tuple(removed_versions.values()), tuple(restored_deletions),
            tuple(retired_duplicates.values()))


def _alias_changes(before, after, version_states):
    """Reconcile saved alias ownership against linked version-transfer audits."""
    def refuse():
        raise ValueError("Existing source aliases were removed or changed without matching transfer evidence.")

    original, actual = before["alias_rows"], after["alias_rows"]
    projected = dict(actual)
    audits = {aid: row for aid, row in after["audits"].items() if aid not in before["audits"]}
    linked = set()
    changes = []
    narrowed = []
    # Use validated chronological version states, including earlier merges.
    for identifier, (operation, subjects, old_json, new_json, when) in sorted(
            audits.items(), key=lambda item: (item[1][-1], item[0]), reverse=True):
        if operation not in {"reassign_version_aliases", "narrow_destination_aliases", "reconcile_transfer_aliases"}:
            continue
        try:
            old, new = json.loads(old_json), json.loads(new_json)
            if set(old) != {"transfer_audit_id", "rows"} or set(new) != set(old):
                refuse()
            tid = old["transfer_audit_id"]
            if tid != new["transfer_audit_id"] or tid in linked or tid not in audits:
                refuse()
            linked.add(tid)
            transfer_op, transfer_subjects, transfer_before, transfer_after, transfer_when = audits[tid]
            if transfer_op != "transfer_version" or transfer_subjects != subjects or transfer_when > when:
                refuse()
            source, destination = json.loads(subjects)
            moving = json.loads(transfer_before)
            if (source == destination or not old["rows"] or len(old["rows"]) != len(new["rows"])
                    or len({row[0] for row in old["rows"]}) != len(old["rows"])):
                refuse()
            for left, right in zip(old["rows"], new["rows"]):
                if (len(left) != 5 or len(right) != 5
                        or not all(isinstance(x, str) for x in (*left, *right))
                        or left[0] != right[0] or left[2] != right[2] or left[4] != right[4]
                        or projected.get(right[0]) != tuple(right)):
                    refuse()
                if operation == "reassign_version_aliases" or (operation == "reconcile_transfer_aliases" and left[1] != right[1]):
                    if (left[1] != source or right[1] != destination or left[3] != right[3]
                            or not left[3].strip()
                            or " ".join(left[3].casefold().split()) != " ".join(moving["platform"].casefold().split())):
                        refuse()
                else:
                    owner = left[1]
                    if owner not in {source, destination} or right[1] != owner:
                        refuse()
                    if owner == source and operation != "reconcile_transfer_aliases":
                        refuse()
                    retained = [row for vid, row in version_states[tid].items()
                                if row[0] == owner and vid != moving["version_id"]]
                    if (left[3] != ""
                            or len(retained) != 1 or right[3] != retained[0][1]
                            or not right[3].strip()
                            or " ".join(right[3].casefold().split()) == " ".join(moving["platform"].casefold().split())):
                        refuse()
                projected[left[0]] = tuple(left)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            refuse()
    if any(projected.get(aid) != row for aid, row in original.items()):
        refuse()
    for aid, row in sorted(original.items()):
        if actual[aid][1] != row[1]:
            changes.append(f"{row[2]!r} [{row[3]}] [alias ID: {aid}]: {row[1]} → {actual[aid][1]}")
        if actual[aid][3] != row[3]:
            narrowed.append(f"{row[2]!r} [alias ID: {aid}]: {row[3] or 'all consoles'} → {actual[aid][3]}")
    added = tuple(
        f"{row[2]!r} [{row[3] or 'all consoles'}] → "
        f"{after['games'][row[1]]!r} [game ID: {row[1]}]"
        for aid, row in sorted(actual.items()) if aid not in original
    )
    return added, tuple(changes), tuple(narrowed)


def summarize_sandbox_changes(baseline_path, working_path) -> SandboxChangeReport:
    """Compute a read-only net editor diff, never accessing the original library."""
    baseline = Path(baseline_path).expanduser().resolve(strict=True)
    working = Path(working_path).expanduser().resolve(strict=True)
    if baseline == working:
        raise ValueError("Sandbox baseline and working copy must be different files.")
    before, after = _read_snapshot(baseline), _read_snapshot(working)
    if (before["games"].keys() != after["games"].keys()
            and not any(aid not in before["audits"] and row[0] in {"merge_logical_games", "merge_duplicate_versions", "merge_distinct_editions", "delete_library_records"}
                        for aid, row in after["audits"].items())):
        raise ValueError("Logical game IDs changed; refusing incomplete comparison.")
    if before["protected"] != after["protected"]:
        raise ValueError(
            "The sandbox contains changes outside title-editor scope. "
            "Review the temporary library before relying on this summary."
        )
    for field in ("separated", "deferred", "audits"):
        prior, current = before[field], after[field]
        if any(key not in current or current[key] != value for key, value in prior.items()):
            raise ValueError(f"Existing {field} evidence was modified or removed.")

    transfers, preferences, retired, version_states, recovered, deleted_games, deleted_versions, restored, duplicates = _version_changes(before, after)
    names = after["games"]
    renamed = tuple(
        f"{before['games'][gid]!r} → {names[gid]!r} [game ID: {gid}]"
        for gid in sorted(names)
        if before["games"][gid] != names[gid]
    )
    aliases, reassigned, narrowed = _alias_changes(before, after, version_states)
    separated = tuple(
        f"{names[left]!r} / {names[right]!r} "
        f"[IDs: {left}, {right}]{' — ' + reason if reason else ''}"
        for (left, right), (reason, _) in sorted(after["separated"].items())
        if (left, right) not in before["separated"]
    )
    deferred = tuple(
        f"{' / '.join(names[gid] for gid in entry.game_ids)} — "
        f"{entry.kind} [evidence: {entry.evidence_signature}]"
        f"{' — ' + entry.reason if entry.reason else ''}"
        for identifier, entry in sorted(after["deferred"].items())
        if identifier not in before["deferred"]
    )
    new_audits = (
        (identifier, payload) for identifier, payload in after["audits"].items()
        if identifier not in before["audits"]
    )
    operations = tuple(
        f"{operation} [audit ID: {identifier}]"
        for identifier, (operation, _game_ids, _old, _new, _when)
        in sorted(new_audits, key=lambda item: (item[1][-1], item[0]))
    )
    return SandboxChangeReport(renamed, aliases, separated, deferred, operations,
                               transfers, preferences, reassigned, narrowed, retired, recovered,
                               deleted_games, deleted_versions, restored, duplicates)
