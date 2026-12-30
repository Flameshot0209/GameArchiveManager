"""Read-only planning for moving an existing saved console version.

A preview is advisory, never a writer authorization or a proof that two
games are equivalent. The first supported planning subset is deliberately
conservative: legacy/incomplete package bindings, affected aliases and saved
reconciliation decisions require their own lifecycle policy before any move.
Historical spreadsheet imports remain immutable and are checked against audited ownership.
A future writer must independently revalidate under a writer reservation.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sqlite3

from . import editor_storage
from .moving_alias_transfer import MovingAlias, plan_moving_aliases
from .global_alias_transfer import (NarrowedAlias, plan_destination_global_aliases,
                                    plan_source_global_aliases, validate_joint_alias_projection)
from .alias_reconciliation_preview import AliasReconciliation, alias_reconciliation_preview
from .deferred_transfer_evidence import PreservedDeferral, affected_deferrals
from .alias_transfer_evidence import RetainedScopedAlias, retained_scoped_aliases
from .import_provenance import PriorImport, affected_imports
from .package_source_bindings import validate_binding_schema
from .package_transfer_evidence import BoundPackage, affected_bound_packages
from .title_aliases import read_aliases
from .title_identity import game_title_keys


@dataclass(frozen=True)
class TransferVersion:
    version_id: str
    platform: str
    edition: str
    preferred: bool


@dataclass(frozen=True)
class TransferGame:
    game_id: str
    title: str
    versions: tuple[TransferVersion, ...]


@dataclass(frozen=True)
class TransferDependency:
    table: str
    subject: str
    records: int | None  # None means the optional module is absent.


@dataclass(frozen=True)
class TransferBlocker:
    code: str
    message: str


@dataclass(frozen=True)
class VersionTransferPreview:
    source: TransferGame
    destination: TransferGame
    version: TransferVersion
    source_preferred_after: str | None
    destination_preferred_after: str | None
    dependencies: tuple[TransferDependency, ...]
    blockers: tuple[TransferBlocker, ...]
    database_path: str
    replacement_preferred_version_id: str | None
    state_token: str
    import_history: tuple[PriorImport, ...] = ()
    package_history: tuple[BoundPackage, ...] = ()
    retained_aliases: tuple[RetainedScopedAlias, ...] = ()
    preserved_deferrals: tuple[PreservedDeferral, ...] = ()
    alias_reconciliation: tuple[AliasReconciliation, ...] = ()
    reassign_moving_aliases: bool = False
    alias_moves: tuple[MovingAlias, ...] = ()
    narrow_destination_aliases: bool = False
    narrowed_aliases: tuple[NarrowedAlias, ...] = ()
    narrow_source_aliases: bool = False

    @property
    def eligible_for_further_review(self) -> bool:
        """No known blocker in this limited preflight; never permission to write."""
        return not self.blockers

    def as_text(self) -> str:
        lines = [
            "EXISTING VERSION TRANSFER — READ-ONLY PREFLIGHT",
            f"From: {self.source.title} [game ID: {self.source.game_id}]",
            f"To: {self.destination.title} [game ID: {self.destination.game_id}]",
            f"Existing version: {self.version.platform} / "
            f"{self.version.edition or '(base edition)'} [version ID: {self.version.version_id}]",
            f"Source preferred after proposed transfer: {self.source_preferred_after or 'unresolved'}",
            f"Destination preferred after proposed transfer: "
            f"{self.destination_preferred_after or 'unresolved'}",
            "",
            "Related saved records (no files inspected):",
        ]
        for dep in self.dependencies:
            value = "module absent" if dep.records is None else str(dep.records)
            lines.append(f"  {dep.table} ({dep.subject}): {value}")
        if self.import_history:
            moved_rows = [record for record in self.import_history
                          if record.version_id == self.version.version_id]
            lines.extend((
                "",
                f"Historical spreadsheet rows affected: {len(self.import_history)} "
                f"({len(moved_rows)} reference the moving version).",
                "Original import game IDs, actions and source evidence remain unchanged.",
                "Exact source reimports reuse their historical decisions without creating records.",
                "A new source fingerprint requires a new review; historical labels are duplicate-risk evidence, not aliases.",
            ))
            for record in moved_rows[:12]:
                lines.append(
                    f"  {record.title_snapshot} / {record.platform_snapshot}: "
                    f"original game ID {record.original_game_id}; "
                    f"stable version ID {record.version_id}"
                )
            if len(moved_rows) > 12:
                lines.append(f"  {len(moved_rows) - 12} additional historical rows; all are preserved and checked.")
        if self.package_history:
            lines.extend(("", "Fully bound packages affected (membership preserved):"))
            for package in self.package_history:
                relation = "moving member" if self.version.version_id in package.version_ids else "retained member"
                lines.append(f"  {package.name} / {package.platform} [{package.package_id}] — {relation}; "
                             f"{len(package.version_ids)} stable member IDs")
            lines.append("Package and binding rows remain unchanged; no archive files inspected.")
        if self.retained_aliases:
            lines.extend(("", "Retained scoped aliases (unchanged owner and console):"))
            for alias in self.retained_aliases:
                lines.append(f"  {alias.source_title} / {alias.platform} [game ID: {alias.game_id}]; "
                             f"retained version IDs: {', '.join(alias.retained_version_ids)}")
            lines.append("These retained aliases are unchanged.")
            if not self.alias_moves and not self.narrowed_aliases:
                lines.append("No alias is moved, created or rewritten by this transfer.")
        if self.preserved_deferrals:
            lines.extend(("", "Saved Review Later decisions preserved:"))
            for record in self.preserved_deferrals:
                lines.append(f"  {record.kind} [{record.decision_id}] — {', '.join(record.game_ids)}; "
                             f"saved reason: {record.reason or '(none)'}")
            lines.append("Original decisions and evidence remain unchanged. Changed version evidence "
                         "may make a saved deferral historical and surface a fresh recommendation. "
                         "Only an exact matching recommendation can reuse that deferral; "
                         "restoring its exact evidence may make it current again.")
        if self.alias_moves:
            lines.extend(("", "Explicitly selected moving-console alias batch:"))
            for move in self.alias_moves:
                lines.append(f"  {move.title} / {move.scope} [alias ID: {move.alias_id}]")
                lines.append(f"    Owner: {move.source_game_id} → {move.destination_game_id}; version ID {move.version_id}")
            lines.append("Alias IDs, labels, scopes and timestamps remain unchanged. Final confirmation required.")
        if self.narrowed_aliases:
            lines.extend(('', 'Explicitly selected global alias narrowing:'))
            for change in self.narrowed_aliases:
                lines.append(f'  {change.title} [{change.alias_id}]: all consoles → {change.scope}; original version ID {change.retained_version_id}; owner {change.owner}')
            lines.append('Owner, ID, title and timestamp preserved. Source narrowing removes coverage of the departing console; destination narrowing prevents incoming coverage. Final confirmation required.')
        if self.alias_reconciliation and not self.alias_moves and not self.narrowed_aliases:
            lines.extend(("", "Alias reconciliation — hypothetical alternatives only:",
                          "Each alternative is evaluated independently against unchanged other aliases.",
                          "No option is selected or approved. Transfer remains blocked until a separate reviewed policy is available."))
            for alias in self.alias_reconciliation:
                lines.append(f"  {alias.title} [{alias.alias_id}] — owner {alias.owner}; "
                             f"scope {alias.scope or 'all consoles'}; saved {alias.created_at}")
                lines.append(f"    Original covered version IDs: {', '.join(alias.original_version_ids) or 'none'}")
                for option in alias.alternatives:
                    lines.append(f"    {option.action}: {option.owner} / {option.scope or 'all consoles'}")
                    lines.append(f"      Projected covered version IDs: {', '.join(option.covered_version_ids) or 'none'}")
                    lines.extend(f"      Conflict: {conflict}" for conflict in option.conflicts)
                    if not option.conflicts:
                        lines.append("      No known conflict in this individual projection; not approval.")
        lines.extend(("", "Preflight blockers:"))
        if self.blockers:
            lines.extend(f"  • {blocker.message}" for blocker in self.blockers)
        else:
            lines.append("  No known blocker in the limited planning subset.")
        lines.extend((
            "",
            "Both logical game IDs and the transferred version ID must remain stable.",
            "No game equivalence, file availability or hash verification is inferred.",
            "No write, merge, transfer, backup or approval has been performed.",
            "Any future writer must independently validate current evidence, "
            "obtain explicit confirmation and use a validated backup and transaction.",
        ))
        return "\n".join(lines)


_VERSION_TABLES = (
    "physical_copies",
    "digital_records",
    "digital_events",
    "digital_file_manifests",
    "existing_archive_locations",
    "archive_package_members",
    "gam_package_source_bindings",
)
from .user_collections import TABLE_SQL as COLLECTION_TABLES, validate_schema as validate_collection_schema

_KNOWN_TABLES = frozenset({
    *COLLECTION_TABLES,
    "games", "game_versions", *_VERSION_TABLES, "archive_packages",
    "spreadsheet_import_rows", "game_title_aliases",
    "gam_package_binding_metadata", *editor_storage.TABLE_SQL,
})


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def _read_game(db: sqlite3.Connection, game_id: str) -> TransferGame:
    row = db.execute("SELECT title FROM games WHERE id=?", (game_id,)).fetchone()
    if row is None:
        raise ValueError("A selected logical game no longer exists.")
    versions = tuple(
        TransferVersion(vid, platform, edition, bool(preferred))
        for vid, platform, edition, preferred in db.execute(
            "SELECT id,platform,edition,is_preferred FROM game_versions "
            "WHERE game_id=? ORDER BY id", (game_id,)
        )
    )
    return TransferGame(game_id, row[0], versions)


def _snapshot(db: sqlite3.Connection) -> tuple:
    """Exact schema and known-table row evidence, including dependent records.

    No filesystem or archive metadata is read. Unknown tables are refused by
    preflight; their schema is recorded but their data is not inspected.
    """
    from .digital import DigitalArchive
    DigitalArchive._manifest_table(db)  # exact existing schema, never create on preview
    validate_collection_schema(db)
    schema = tuple(db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ))
    tables = tuple(
        (name, tuple(sorted(db.execute(f'SELECT * FROM "{name}"'), key=repr)))
        for kind, name, _, _ in schema
        if kind == "table" and (name in _KNOWN_TABLES or name == "sqlite_sequence")
    )
    return schema, tables


def _state_token(db: sqlite3.Connection) -> str:
    return sha256(repr(_snapshot(db)).encode("utf-8")).hexdigest()


def _validate_core_shape(db: sqlite3.Connection) -> None:
    for table, columns in (
        ("games", (("id", "TEXT", 1, 0), ("title", "TEXT", 0, 0))),
        ("game_versions", (
            ("id", "TEXT", 1, 0), ("game_id", "TEXT", 0, 0),
            ("platform", "TEXT", 0, 0), ("edition", "TEXT", 0, 0),
            ("is_preferred", "INTEGER", 0, 0),
        )),
    ):
        actual = tuple(
            (row[1], row[2].upper(), row[5], row[6])
            for row in db.execute(f'PRAGMA table_xinfo("{table}")')
        )
        if actual != columns:
            raise ValueError("Unreviewed core library table structure: " + table)
    foreign = tuple(db.execute("PRAGMA foreign_key_list(game_versions)"))
    if len(foreign) != 1 or foreign[0][2:7] != (
        "games", "game_id", "id", "NO ACTION", "RESTRICT"
    ):
        raise ValueError("Unreviewed game-version ownership constraints.")


def preview_version_transfer(
    database_path: str | Path,
    source_game_id: str,
    destination_game_id: str,
    version_id: str,
    *,
    replacement_preferred_version_id: str | None = None,
    reassign_moving_aliases: bool = False,
    narrow_destination_aliases: bool = False,
    narrow_source_aliases: bool = False,
) -> VersionTransferPreview:
    """Inspect both saved identities and dependency evidence in one RO transaction."""
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Transfer preview requires an existing library file.")
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    )) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _preview_in_transaction(
            db, path, source_game_id, destination_game_id, version_id,
            replacement_preferred_version_id=replacement_preferred_version_id,
            reassign_moving_aliases=reassign_moving_aliases,
            narrow_destination_aliases=narrow_destination_aliases,
            narrow_source_aliases=narrow_source_aliases,
        )


def _preview_in_transaction(
    db: sqlite3.Connection,
    path: Path,
    source_game_id: str,
    destination_game_id: str,
    version_id: str,
    *,
    replacement_preferred_version_id: str | None = None,
    reassign_moving_aliases: bool = False,
    narrow_destination_aliases: bool = False,
    narrow_source_aliases: bool = False,
) -> VersionTransferPreview:
    """Same preflight used by the reader and the reserved writer transaction."""
    if not db.in_transaction:
        raise RuntimeError("Transfer preflight requires a consistent transaction.")
    ids = (source_game_id, destination_game_id, version_id)
    if any(not isinstance(value, str) or not value.strip() for value in ids):
        raise ValueError("Choose existing source, destination and version IDs.")
    if source_game_id == destination_game_id:
        raise ValueError("Transfer requires two distinct logical games.")
    if replacement_preferred_version_id is not None and (
        not isinstance(replacement_preferred_version_id, str)
        or not replacement_preferred_version_id.strip()
    ):
        raise ValueError("Choose an explicit replacement preferred version ID.")
    blockers: list[TransferBlocker] = []
    dependencies: list[TransferDependency] = []

    def block(code: str, message: str) -> None:
        blockers.append(TransferBlocker(code, message))

    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Master Library schema v1 required.")
    _validate_core_shape(db)
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Library has broken foreign keys; review required.")

    tables = {
        name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) if not name.startswith("sqlite_")
    }
    unknown = sorted(tables - _KNOWN_TABLES)
    if unknown:
        block("unknown_tables", "Unreviewed library tables: " + ", ".join(unknown))
    unknown_triggers = sorted(
        name for name, in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ) if name not in {
            "gam_package_binding_no_update", "gam_package_binding_no_delete"
        }
    )
    if unknown_triggers:
        block("unknown_triggers", "Unreviewed library triggers: " + ", ".join(unknown_triggers))

    views = tuple(name for name, in db.execute(
        "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
    ))
    if views:
        block("unknown_views", "Unreviewed library views: " + ", ".join(views))

    aliases = read_aliases(db)
    editor_present = editor_storage.validate_extension(db)
    validate_binding_schema(db)
    source = _read_game(db, source_game_id)
    destination = _read_game(db, destination_game_id)
    moving = next((v for v in source.versions if v.version_id == version_id), None)
    if moving is None:
        raise ValueError("The selected version does not belong to the source game.")

    remaining = tuple(v for v in source.versions if v.version_id != version_id)
    if not remaining:
        block("last_source_version", "The source game would be left without any versions; "
              "that requires a separately reviewed logical-game merge.")
    source_preferred = tuple(v.version_id for v in source.versions if v.preferred)
    target_preferred = tuple(v.version_id for v in destination.versions if v.preferred)
    source_after = source_preferred[0] if len(source_preferred) == 1 else None
    destination_after = target_preferred[0] if len(target_preferred) == 1 else None
    if len(source_preferred) != 1 or len(target_preferred) != 1:
        block("invalid_preferences", "Both games must have exactly one current preferred version.")
    if moving.preferred:
        source_after = None
        if any(v.version_id == replacement_preferred_version_id for v in remaining):
            source_after = replacement_preferred_version_id
        else:
            block("replacement_required", "Choose an explicit remaining source version as preferred.")
    elif replacement_preferred_version_id is not None:
        block("unexpected_replacement", "A nonpreferred transfer must not change the source preference.")

    if any(_norm(v.platform) == _norm(moving.platform)
           for v in destination.versions):
        block("destination_console_exists",
              "Destination already has this console; duplicate or distinct editions "
              "need separate review rather than an automatic merge.")

    # A version move can change how either game's console qualifiers are
    # interpreted. Do not alter canonical identity context in this first writer.
    affected = {source_game_id, destination_game_id}
    games = {}
    for gid, title in db.execute("SELECT id,title FROM games ORDER BY id"):
        platforms = tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=? ORDER BY id", (gid,)
        ))
        future = (tuple(v.platform for v in remaining) if gid == source_game_id
                  else platforms + (moving.platform,) if gid == destination_game_id
                  else platforms)
        old_keys = game_title_keys(title, platforms)
        new_keys = game_title_keys(title, future)
        if gid in affected and old_keys != new_keys:
            block("title_context_change", f"Console qualifiers change canonical title "
                  f"evidence for {title} [game ID: {gid}]; review identity first.")
        games[gid] = (title, future, new_keys)

    seen_pairs = set()
    for gid in (source_game_id, destination_game_id):
        title, platforms, keys = games[gid]
        for other_id, (other_title, other_platforms, other_keys) in games.items():
            pair = tuple(sorted((gid, other_id)))
            if gid == other_id or pair in seen_pairs:
                continue
            if ({_norm(p) for p in platforms} & {_norm(p) for p in other_platforms}
                    and keys & other_keys):
                seen_pairs.add(pair)
                block("competing_title", f"Competing stored title evidence: "
                      f"{title} [{gid}] and {other_title} [{other_id}].")

    # Physical/digital attachments follow the stable version ID. Package
    # and binding relationships anywhere on either affected game require a
    # separate policy, because their reimport semantics can depend on identity.
    for table in _VERSION_TABLES:
        count = None
        package = table in {"archive_package_members", "gam_package_source_bindings"}
        subject = "affected games' versions" if package else "moving version"
        if table in tables:
            if package:
                count = db.execute(
                    f'SELECT COUNT(*) FROM "{table}" t JOIN game_versions v '
                    'ON t.version_id=v.id WHERE v.game_id IN (?,?)',
                    (source_game_id, destination_game_id),
                ).fetchone()[0]
            else:
                count = db.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE version_id=?', (version_id,)
                ).fetchone()[0]
        dependencies.append(TransferDependency(table, subject, count))
    package_history = ()
    try:
        package_history = affected_bound_packages(db, source_game_id, destination_game_id, version_id)
    except (ValueError, sqlite3.Error) as exc:
        block("package_provenance", "Package membership requires separate review: " + str(exc))

    count = None
    import_history = ()
    if "spreadsheet_import_rows" in tables:
        count = db.execute(
            "SELECT COUNT(*) FROM spreadsheet_import_rows i "
            "LEFT JOIN game_versions v ON v.id=i.version_id "
            "WHERE i.version_id=? OR i.game_id IN (?,?) OR v.game_id IN (?,?)",
            (version_id, source_game_id, destination_game_id,
             source_game_id, destination_game_id)
        ).fetchone()[0]
        try:
            import_history = affected_imports(db, source_game_id, destination_game_id, version_id)
            if len(import_history) != count:
                raise ValueError("Incomplete historical import evidence.")
        except (ValueError, sqlite3.Error) as exc:
            block("import_provenance", "Spreadsheet import history cannot be safely reconciled: " + str(exc))
    dependencies.append(TransferDependency(
        "spreadsheet_import_rows", "affected games or moving version", count
    ))

    alias_count = (sum(gid in affected for gid, _, _ in aliases)
                   if "game_title_aliases" in tables else None)
    dependencies.append(TransferDependency("game_title_aliases", "affected games", alias_count))
    retained_aliases = ()
    alias_moves = ()
    narrowed_aliases = ()
    if any(type(choice) is not bool for choice in
           (narrow_destination_aliases, narrow_source_aliases, reassign_moving_aliases)):
        raise ValueError("Explicit alias choices must be boolean.")
    try:
        if reassign_moving_aliases:
            alias_moves = plan_moving_aliases(db, source_game_id, destination_game_id, version_id, validate=False)
        if narrow_destination_aliases:
            narrowed_aliases += plan_destination_global_aliases(db, source_game_id, destination_game_id, version_id, validate=False)
        if narrow_source_aliases:
            narrowed_aliases += plan_source_global_aliases(db, source_game_id, destination_game_id, version_id, validate=False)
        if alias_moves or narrowed_aliases:
            validate_joint_alias_projection(db, source_game_id, destination_game_id, version_id,
                                            alias_moves, narrowed_aliases)
    except ValueError as exc:
        block("alias_policy", str(exc))
    if alias_count:
        try:
            retained_aliases = retained_scoped_aliases(
                db, source_game_id, destination_game_id, moving.platform,
                excluded=(tuple((m.source_game_id, m.title, m.scope) for m in alias_moves)
                          + tuple((n.owner, n.title, '') for n in narrowed_aliases)),
            )
        except ValueError as exc:
            block("alias_policy", str(exc))

    # Third-game aliases may qualify on any future console of either
    # affected game, not only the moved version's console.
    for owner, name, scope in aliases:
        if owner in affected:
            continue
        owner_platforms = games[owner][1]
        alias_keys = game_title_keys(name, (scope,) if scope else owner_platforms)
        for gid in (source_game_id, destination_game_id):
            _, future_platforms, keys = games[gid]
            if scope and _norm(scope) not in {_norm(p) for p in future_platforms}:
                continue
            if keys & alias_keys:
                block("competing_alias", f"Another saved game's alias needs review: "
                      f"{name} [game ID: {owner}].")
                break

    separate_count = deferred_count = None
    if editor_present:
        separate_count = db.execute(
            "SELECT COUNT(*) FROM gam_editor_separate "
            "WHERE game_a IN (?,?) OR game_b IN (?,?)",
            (source_game_id, destination_game_id, source_game_id, destination_game_id)
        ).fetchone()[0]
        deferred_count = db.execute(
            "SELECT COUNT(DISTINCT decision_id) FROM gam_editor_deferred_subjects "
            "WHERE game_id IN (?,?)", (source_game_id, destination_game_id)
        ).fetchone()[0]
    dependencies.extend((
        TransferDependency("gam_editor_separate", "affected games", separate_count),
        TransferDependency("gam_editor_deferred_subjects", "affected games", deferred_count),
    ))
    if separate_count:
        block("keep_separate", "Saved Keep Separate decisions involve an affected game; "
              "do not reinterpret them automatically.")
    preserved_deferrals = ()
    if deferred_count:
        try:
            preserved_deferrals = affected_deferrals(db, source_game_id, destination_game_id)
            if len(preserved_deferrals) != deferred_count:
                raise ValueError("Incomplete saved Review Later evidence.")
        except ValueError as exc:
            block("deferred_review", str(exc))


    return VersionTransferPreview(
        source, destination, moving, source_after, destination_after,
        tuple(dependencies), tuple(blockers), str(path),
        replacement_preferred_version_id, _state_token(db), import_history, package_history,
        retained_aliases, preserved_deferrals,
        alias_reconciliation_preview(db, source_game_id, destination_game_id, version_id),
        reassign_moving_aliases, alias_moves, narrow_destination_aliases, narrowed_aliases, narrow_source_aliases,
    )
