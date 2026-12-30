"""Development-only, additive editor metadata; no initialization on reads.

The core library schema remains version 1. This extension has its own ownership
and version marker and is installed only inside an explicitly confirmed editor
transaction. Existing/partial/foreign extensions are rejected, never migrated.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import nullcontext
from functools import wraps
import json
import re
import sqlite3


OWNER = "game-archive-manager/title-editor/development"
VERSION = 1
TABLE_SQL = {
    "gam_editor_meta": """CREATE TABLE gam_editor_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        owner TEXT NOT NULL,
        version INTEGER NOT NULL,
        development_only INTEGER NOT NULL CHECK(development_only=1)
    )""",
    "gam_editor_separate": """CREATE TABLE gam_editor_separate (
        game_a TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
        game_b TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(game_a,game_b), CHECK(game_a < game_b)
    )""",
    "gam_editor_deferred": """CREATE TABLE gam_editor_deferred (
        id TEXT PRIMARY KEY,
        subjects_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        evidence_signature TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(subjects_key,kind,evidence_signature)
    )""",
    "gam_editor_deferred_subjects": """CREATE TABLE gam_editor_deferred_subjects (
        decision_id TEXT NOT NULL REFERENCES gam_editor_deferred(id) ON DELETE RESTRICT,
        game_id TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
        PRIMARY KEY(decision_id,game_id)
    )""",
    "gam_editor_audit": """CREATE TABLE gam_editor_audit (
        id TEXT PRIMARY KEY,
        operation TEXT NOT NULL,
        game_ids_json TEXT NOT NULL,
        before_json TEXT NOT NULL,
        after_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
}


def _sql_key(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold().replace('"', '').rstrip(';')


def validate_extension(db: sqlite3.Connection) -> bool:
    """Return presence; reject partial, foreign or newer editor metadata."""
    found = {name: sql for name, sql in db.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='table'") if name in TABLE_SQL}
    if not found:
        return False
    if set(found) != set(TABLE_SQL):
        raise ValueError("Incomplete editor extension; refusing automatic migration")
    for name, sql in found.items():
        if _sql_key(sql) != _sql_key(TABLE_SQL[name]):
            raise ValueError("Foreign editor table structure: " + name)
    if db.execute("SELECT singleton,owner,version,development_only FROM gam_editor_meta").fetchall() != [
        (1, OWNER, VERSION, 1)
    ]:
        raise ValueError("Unknown editor extension ownership/version; review required")
    for record in db.execute("SELECT id,subjects_key,evidence_json FROM gam_editor_deferred"):
        subjects = tuple(row[0] for row in db.execute(
            "SELECT game_id FROM gam_editor_deferred_subjects WHERE decision_id=? ORDER BY game_id",
            (record[0],)))
        if not subjects or json.dumps(subjects, separators=(',', ':')) != record[1]:
            raise ValueError("Editor deferred subjects differ from stored evidence")
        try:
            evidence = json.loads(record[2])
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid stored deferred evidence") from error
        if (not isinstance(evidence, dict) or evidence.get('game_ids') != list(subjects)
                or not isinstance(evidence.get('games'), list)):
            raise ValueError("Invalid stored deferred evidence")
    return True


def create_extension(db: sqlite3.Connection) -> None:
    if validate_extension(db):
        return
    if not db.in_transaction:
        raise RuntimeError("Editor metadata requires the confirmed writer transaction")
    for sql in TABLE_SQL.values():
        db.execute(sql)
    db.execute("INSERT INTO gam_editor_meta VALUES (1,?,?,1)", (OWNER, VERSION))


@dataclass(frozen=True)
class DeferredDecision:
    game_ids: tuple[str, ...]
    kind: str
    evidence_signature: str
    reason: str
    created_at: str
    decision_id: str
    evidence_json: str


def separate_pairs(db: sqlite3.Connection) -> tuple[tuple[str, str], ...]:
    if not validate_extension(db):
        return ()
    return tuple(db.execute("SELECT game_a,game_b FROM gam_editor_separate ORDER BY game_a,game_b"))


def deferred(db: sqlite3.Connection) -> tuple[DeferredDecision, ...]:
    if not validate_extension(db):
        return ()
    records = []
    for identifier, subjects, kind, signature, evidence, reason, time in db.execute(
        "SELECT id,subjects_key,kind,evidence_signature,evidence_json,reason,created_at "
        "FROM gam_editor_deferred ORDER BY subjects_key,kind,evidence_signature"
    ):
        records.append(DeferredDecision(tuple(json.loads(subjects)), kind, signature,
                                        reason, time, identifier, evidence))
    return tuple(records)


def scoped_title_admission(context, kind, *, development_mode=False, confirmed=False):
    """Hold the shared exact generated workload gate over an entire writer.

    Existing callers without a generated context retain their established
    validation. The scope's own guards and transaction checks still run.
    """
    if context is None:
        return nullcontext()
    from .generated_title_storage import GeneratedTitleStorage
    if type(context) is not GeneratedTitleStorage:
        # The existing service validates all other storage-context types
        # before any write. Keep its established refusal behavior.
        return nullcontext()
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated editor operation confirmation required.")
    return context.placement.admission(kind, confirmed=confirmed)


def scoped_write(kind):
    def decorate(function):
        @wraps(function)
        def execute(*args, **kwargs):
            context = kwargs.get("storage_context")
            from .application_title_storage import ApplicationTitleStorage
            if type(context) is ApplicationTitleStorage:
                if kwargs.get("development_mode") is not True or kwargs.get("confirmed") is not True:
                    raise PermissionError("Explicit title operation confirmation required")
                with context.advanced_admission():
                    return function(*args, **kwargs)
            with scoped_title_admission(context, kind,
                    development_mode=kwargs.get("development_mode", False),
                    confirmed=kwargs.get("confirmed", False)):
                return function(*args, **kwargs)
        return execute
    return decorate

def validate_application_projection(context, db, backup):
    from .application_title_storage import ApplicationTitleStorage
    if type(context) is ApplicationTitleStorage:
        context.validate_projection(db, backup)
