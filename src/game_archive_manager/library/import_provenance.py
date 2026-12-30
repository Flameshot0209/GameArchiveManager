"""Read-only historical import identity, distinct from current version ownership.

An imported row is immutable evidence of the original mapping. An audited
version transfer may change the current owner, never the original row. Reuse
means repeating the historical decision without creating or moving anything.
No title equivalence or file verification is inferred from this history.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3

from . import editor_storage
from .title_identity import game_title_keys, version_key
from .package_transfer_evidence import bound_label_keys


@dataclass(frozen=True)
class PriorImport:
    action: str
    original_game_id: str
    version_id: str
    archival_intent: str
    raw_cells_json: str
    title_snapshot: str
    platform_snapshot: str
    imported_at: str
    current_game_id: str
    current_title: str

    @property
    def moved(self) -> bool:
        return self.original_game_id != self.current_game_id

    def as_text(self) -> str:
        return (
            "EXACT PREVIOUS IMPORT — HISTORICAL MAPPING (read only)\n"
            f"Original imported title/console: {self.title_snapshot} / {self.platform_snapshot}\n"
            f"Historical game ID: {self.original_game_id}\n"
            f"Stable version ID: {self.version_id}\n"
            f"Current owner: {self.current_title} [game ID: {self.current_game_id}]\n"
            f"Original action: {self.action}\n"
            + ("Audited version transfer changed the owner. " if self.moved else "")
            + "Reuse Previous Import repeats the historical decision as a no-op; "
            "it does not create, attach, move or verify a version."
        )


def _exists(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spreadsheet_import_rows'"
    ).fetchone() is not None


def _moment(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError
        return stamp
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid import/transfer history timestamp; review required.") from exc


def _transfer_history(db):
    """Validate transfer audit structure before using it as ownership evidence."""
    if not editor_storage.validate_extension(db):
        return {}
    grouped = {}
    fields = {"version_id", "platform", "edition", "owner_game_id",
              "source_preferred", "destination_preferred"}
    for aid, subjects, before_json, after_json, created in db.execute(
        "SELECT id,game_ids_json,before_json,after_json,created_at "
        "FROM gam_editor_audit WHERE operation='transfer_version'"
    ):
        try:
            pair = json.loads(subjects)
            before, after = json.loads(before_json), json.loads(after_json)
            if (not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]
                    or not all(isinstance(x, str) and x for x in pair)
                    or not isinstance(before, dict) or not isinstance(after, dict)
                    or set(before) != fields or set(after) != fields
                    or not all(isinstance(x, str) for x in (*before.values(), *after.values()))
                    or not before["version_id"] or not before["platform"]
                    or any(before[k] != after[k] for k in ("version_id", "platform", "edition"))
                    or before["owner_game_id"] != pair[0] or after["owner_game_id"] != pair[1]
                    or before["destination_preferred"] != after["destination_preferred"]
                    or not all(before[k] and after[k] for k in
                               ("source_preferred", "destination_preferred"))):
                raise ValueError
            stamp = _moment(created)
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError("Invalid saved transfer audit; review required.") from exc
        grouped.setdefault(before["version_id"], []).append(
            (stamp, aid, pair[0], pair[1], before["platform"], before["edition"])
        )
    for events in grouped.values():
        events.sort(key=lambda event: (event[0], event[1]))
    return grouped


_SELECT = """
    SELECT i.action,i.game_id,i.version_id,i.archival_intent,i.raw_cells_json,
           i.title_snapshot,i.platform_snapshot,i.imported_at,
           v.game_id,g.title,v.platform,v.edition,original.id
    FROM spreadsheet_import_rows i
    LEFT JOIN game_versions v ON v.id=i.version_id
    LEFT JOIN games g ON g.id=v.game_id
    LEFT JOIN games original ON original.id=i.game_id
"""


def _validated(row, history):
    action, original, vid, intent, raw, title, platform, imported, owner, current_title, actual_platform, edition, original_exists = row
    if (owner is None or current_title is None or original_exists is None
            or not isinstance(platform, str) or not isinstance(actual_platform, str)
            or version_key("", platform)[1] != version_key("", actual_platform)[1]
            or action not in {"create_game", "add_version", "use_version"}
            or not isinstance(title, str) or not title.strip()):
        raise ValueError("Previous import has missing or incompatible saved identity; review required.")
    events = history.get(vid, ())
    if events:
        imported_time = _moment(imported)
        # Validate the full chain, then determine its owner at the original
        # import instant. Equal timestamps are ambiguous, never tie-broken
        # into authority. New imports record microseconds to avoid truncation.
        chain_owner = events[0][2]
        owner_at_import = chain_owner
        last = None
        for stamp, _, source, destination, console, saved_edition in events:
            if (stamp == imported_time or stamp == last or source != chain_owner
                    or console != actual_platform or saved_edition != edition):
                raise ValueError("Transfer history does not establish the imported version's owner.")
            chain_owner = destination
            if stamp < imported_time:
                owner_at_import = destination
            last = stamp
        if owner_at_import != original or chain_owner != owner:
            raise ValueError("Transfer history does not establish the imported version's owner.")
    elif original != owner:
        raise ValueError("Previous import owner changed without recorded transfer evidence.")
    return PriorImport(action, original, vid, intent, raw, title, platform,
                       imported, owner, current_title)


def prior_import(db: sqlite3.Connection, source_sha: str, worksheet: str,
                 source_row: int) -> PriorImport | None:
    if not _exists(db):
        return None
    row = db.execute(_SELECT + " WHERE i.source_sha256=? AND i.worksheet=? AND i.source_row=?",
                     (source_sha, worksheet, source_row)).fetchone()
    return None if row is None else _validated(row, _transfer_history(db))


def affected_imports(db: sqlite3.Connection, source: str, destination: str,
                     version: str) -> tuple[PriorImport, ...]:
    if not _exists(db):
        return ()
    rows = db.execute(_SELECT + """
        WHERE i.version_id=? OR i.game_id IN (?,?) OR v.game_id IN (?,?)
        ORDER BY i.source_sha256,i.worksheet,i.source_row
    """, (version, source, destination, source, destination)).fetchall()
    history = _transfer_history(db) if rows else {}
    return tuple(_validated(row, history) for row in rows)


def _former_source_alias_keys(db):
    """A removed source-global scope is historical duplicate-risk evidence.

    The linked audit does not authorize an alias match or a new game. Refuse
    malformed evidence rather than silently losing the former label.
    """
    if not editor_storage.validate_extension(db):
        return frozenset()
    audits = {row[0]: row[1:] for row in db.execute(
        "SELECT id,operation,game_ids_json,before_json,after_json,created_at FROM gam_editor_audit"
    )}
    keys = set()
    linked = set()
    for op, subjects, old_json, new_json, stamp in audits.values():
        if op != "reconcile_transfer_aliases":
            continue
        try:
            old, new = json.loads(old_json), json.loads(new_json)
            tid = old["transfer_audit_id"]
            transfer_op, pair, before_json, after_json, transfer_stamp = audits[tid]
            source, destination = json.loads(subjects)
            before, after = json.loads(before_json), json.loads(after_json)
            if (set(old) != {"transfer_audit_id", "rows"} or set(new) != set(old)
                    or tid != new["transfer_audit_id"] or tid in linked
                    or transfer_op != "transfer_version" or pair != subjects
                    or _moment(transfer_stamp) > _moment(stamp)
                    or before["owner_game_id"] != source or after["owner_game_id"] != destination
                    or not old["rows"] or len(old["rows"]) != len(new["rows"])
                    or len({r[0] for r in old["rows"]}) != len(old["rows"])):
                raise ValueError
            linked.add(tid)
            for left, right in zip(old["rows"], new["rows"]):
                if (len(left) != 5 or len(right) != 5
                        or not all(isinstance(x, str) for x in (*left, *right))
                        or left[0] != right[0] or left[2] != right[2] or left[4] != right[4]):
                    raise ValueError
                if left[1] == source and right[1] == source and left[3] == "":
                    if not right[3].strip() or version_key("", right[3])[1] == version_key("", before["platform"])[1]:
                        raise ValueError
                    departing = before["platform"]
                    keys.update((key, version_key("", departing)[1])
                                for key in game_title_keys(left[2], (right[3], departing)))
        except (TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
            raise ValueError("Invalid saved alias reconciliation audit; review required.") from exc
    return frozenset(keys)


def moved_import_keys(db: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    """Old source labels are duplicate-risk evidence, not accepted aliases.

    An altered source fingerprint is a new import, not an exact reimport.
    Its matching historic title/console must not automatically create a
    duplicate version, even if a prior transfer changed its display owner.
    """
    package_keys = bound_label_keys(db) | _former_source_alias_keys(db)
    if not _exists(db):
        return package_keys
    rows = db.execute(_SELECT + """
        WHERE v.id IS NULL OR v.game_id<>i.game_id
    """).fetchall()
    history = _transfer_history(db) if rows else {}
    return package_keys | frozenset(version_key(item.title_snapshot, item.platform_snapshot)
                     for item in (_validated(row, history) for row in rows))
