"""Exact historical artwork binding for a confirmed application title correction."""
from dataclasses import asdict, replace
import json

from .editor_storage import validate_extension


def matches_confirmed_rename(db, assignment, version):
    """Never infer artwork identity from an alias or title similarity.

    The editor records the exact prior assignment in its library transaction;
    no separate cache write or cross-database commit is required.
    """
    if replace(assignment.version, title=version.title) != version:
        return False
    if assignment.version == version:
        return True
    current = db.execute(
        "SELECT v.game_id,g.title,v.platform,v.edition FROM game_versions v "
        "JOIN games g ON g.id=v.game_id WHERE v.id=?", (version.version_id,)
    ).fetchone()
    if current != (version.game_id, version.title, version.platform, version.edition):
        return False
    if not validate_extension(db):
        return False
    for subjects, after in db.execute(
        "SELECT game_ids_json,after_json FROM gam_editor_audit WHERE operation='rename' "
        "ORDER BY created_at DESC,rowid DESC"
    ):
        if json.loads(subjects) != [version.game_id]:
            continue
        evidence = json.loads(after)
        return (type(evidence) is dict
                and type(evidence.get("linked_artwork")) is list
                and evidence.get("title") == version.title
                and evidence.get("remember_old_title") is True
                and asdict(assignment) in evidence.get("linked_artwork", []))
    return False
