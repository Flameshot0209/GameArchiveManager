"""Shared read-only filters across Library and Title Editor."""
from .console_aliases import canonical_console

UNASSIGNED = "\x00"
def console_label(platform):
    return canonical_console(platform) or str(platform or "Unknown platform")

def collection_memberships(db, *, game_id=None):
    """Read collection identities through the same read-only library snapshot."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {}
    if "archive_packages" in tables or "archive_package_members" in tables:
        if not {"archive_packages", "archive_package_members"} <= tables:
            raise RuntimeError("Incomplete collection schema")
        where=" WHERE v.game_id=?" if game_id is not None else ""
        for gid, name in db.execute("""
            SELECT DISTINCT v.game_id,p.package_name
            FROM archive_packages p
            JOIN archive_package_members m ON m.package_id=p.id
            JOIN game_versions v ON v.id=m.version_id
            """+where+" ORDER BY p.package_name COLLATE NOCASE",(game_id,) if game_id is not None else ()):
            result.setdefault(gid, []).append(name)
    from .user_collections import memberships
    for gid, _, name in memberships(db,game_id=game_id):
        names = result.setdefault(gid, [])
        if name not in names:
            names.append(name)
    return result

def facets(game, active_downloads=(), *, editor=False):
    versions = game.get("versions", ())
    values = {
        "Console": {console_label(v.get("platform")) for v in versions},
        "Collections": set(game.get("collections") or (UNASSIGNED,)),
        "Versions": {"Multiple versions" if len(versions)>1 else "Single version" if versions else "No versions"},
    }
    if editor:
        values["Aliases"] = {"Has aliases" if game.get("has_aliases") else "No aliases"}
    else:
        statuses = set()
        for v in versions:
            if v.get("verified") is True:
                statuses.add("Verified")
            else:
                statuses.add("Not verified")
            if v.get("id") in active_downloads:
                statuses.add("Downloading")
        values["Archive status"] = statuses
        values["Physical copies"] = {"Owned" if any(v.get("physical_copies",0) for v in versions) else "None"}
    return values

def matches_filters(values, selected):
    return all(not choices or bool(values.get(group, set()) & choices)
               for group, choices in selected.items())


def matches_record_filters(game, selected, active_downloads=(), *, editor=False):
    """A console/status/copy combination must describe at least one same version."""
    if not matches_filters(facets(game, active_downloads, editor=editor), selected):
        return False
    dimensions = ("Console",) if editor else ("Console", "Archive status", "Physical copies")
    version_filters = {group: selected[group] for group in dimensions if selected.get(group)}
    if not version_filters:
        return True
    return any(matches_filters(facets({"versions": [version]}, active_downloads, editor=editor),
                               version_filters)
               for version in game.get("versions", ()))
