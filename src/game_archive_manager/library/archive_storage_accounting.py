"""Read-only accounting for approved archives, using explicitly refreshed scopes.

Logical file lengths are not allocated disk space. Historical registration is
not proof of current availability, content integrity or valid current game
metadata. Observations are transient; injected providers are trusted fixtures.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from .archive_inventory import ArchiveInventory, InventoryScope
from .archive_matching import MatchTarget, _validate_inventory
from .drive_identity import ArchiveLocation, DriveRegistryView
from .persistent_archive_associations import PersistentArchiveAssociations, _collect


@dataclass(frozen=True)
class AccountingRequest:
    scope: InventoryScope
    provider: object = None  # None selects the guarded native fixture adapter


@dataclass(frozen=True)
class AccountedLocation:
    location: ArchiveLocation
    target: MatchTarget
    historical_bytes: int
    physical_identity: tuple[str, str]
    status: str
    observed_paths: tuple[str, ...]


@dataclass(frozen=True)
class VolumeAccounting:
    volume_id: str
    registered_paths: int
    historical_unique_files: int
    historical_logical_bytes: int
    located_paths: int
    observed_unique_files: int
    observed_logical_bytes: int


@dataclass(frozen=True)
class ArchiveAccounting:
    history_revision: int
    inventories: tuple[ArchiveInventory, ...]
    locations: tuple[AccountedLocation, ...]
    volumes: tuple[VolumeAccounting, ...]

    @property
    def historical_logical_bytes(self):
        return sum(v.historical_logical_bytes for v in self.volumes)

    @property
    def observed_logical_bytes(self):
        return sum(v.observed_logical_bytes for v in self.volumes)

    @property
    def observed_unique_files(self):
        return sum(v.observed_unique_files for v in self.volumes)

    @property
    def observed_paths(self):
        return sum(v.located_paths for v in self.volumes)

    @property
    def all_registered_locations_observed(self):
        return all(r.status == "located" for r in self.locations)

    @property
    def complete(self):
        return self.all_registered_locations_observed and all(i.reviewable for i in self.inventories)

    @property
    def observed_version_ids(self):
        """Historical target coverage of located files, not current catalog validation."""
        versions = set()
        for row in self.locations:
            if row.status == "located":
                if row.target.kind == "version":
                    versions.add(row.target.target_id)
                else:
                    versions.update(row.target.member_version_ids)
        return tuple(sorted(versions))


def _covered(location, scope):
    # Match the exact volume-relative directory and the explicit extensions.
    relative = location.relative_path
    name = relative.rsplit("\\", 1)[-1]
    return (location.volume_id == scope.volume_id
            and relative.startswith(scope.directory[3:] + "\\")
            and "." in name and "." + name.rsplit(".", 1)[-1].lower() in scope.extensions)


def _metadata(row):
    return row.physical_identity_candidate, row.size_bytes, row.modified_token


def account_archive_storage(store: PersistentArchiveAssociations, *,
                            view: DriveRegistryView, requests: tuple[AccountingRequest, ...],
                            inventory_authorized=False) -> ArchiveAccounting:
    """Refresh only explicit scopes and summarize historical approved locations.

    Partial inventory candidates are not used. An approved path absent from a
    complete covering scope is not observed, not proof of deletion. Unscanned
    locations remain unknown. Conflicting samples exclude the affected physical
    identity, including inconsistencies observed on unregistered aliases.
    No archive contents or database writes, no automatic scan of other drives.
    """
    if inventory_authorized is not True:
        raise PermissionError("Explicit inventory authorization required.")
    if type(store) is not PersistentArchiveAssociations or type(view) is not DriveRegistryView:
        raise ValueError("Exact association store and volume view required.")
    if (not isinstance(requests, tuple) or len(requests) > 128
            or any(type(r) is not AccountingRequest or type(r.scope) is not InventoryScope
                   for r in requests)):
        raise ValueError("Explicit bounded accounting requests required.")
    if len({r.scope for r in requests}) != len(requests):
        raise ValueError("Duplicate inventory scope.")
    for request in requests:
        scope = request.scope
        expected = ArchiveLocation(scope.volume_id, scope.directory[3:])
        if view.locate_path(scope.directory) != expected or scope.directory not in view.resolve_candidates(expected):
            raise ValueError("Accounting scope does not match current volume evidence.")

    history = store.history()
    registered = _collect(history)
    inventories = []
    samples = defaultdict(set)
    identities = defaultdict(set)
    per_scope = []
    for request in requests:
        inv = store._refresh(view, request.scope, request.provider)
        if type(inv) is not ArchiveInventory or inv.scope != request.scope:
            raise ValueError("Unexpected inventory evidence.")
        inventories.append(inv)
        if not inv.reviewable:
            continue
        _validate_inventory(inv)
        if (type(inv.entries_seen) is not int or not len(inv.candidates) <= inv.entries_seen <= inv.scope.max_entries
                or len(inv.candidates) > inv.scope.max_candidates):
            raise ValueError("Invalid inventory counts.")
        rows = {}
        for row in inv.candidates:
            rows[row.location] = row
            samples[row.location].add(_metadata(row))
            identities[row.physical_identity_candidate].add((row.size_bytes, row.modified_token))
        per_scope.append((inv.scope, rows))

    # Every contradictory location observation poisons both candidate identities.
    conflicts = {key for key, vals in identities.items() if len(vals) > 1}
    for location, vals in samples.items():
        if len(vals) > 1 or any(_covered(location, scope) and location not in rows
                               for scope, rows in per_scope):
            conflicts.update(value[0] for value in vals)
            if location in registered:
                conflicts.add(registered[location][0])

    provisional = []
    for location, (identity, size, token, target) in sorted(
            registered.items(), key=lambda pair: (pair[0].volume_id, pair[0].relative_path)):
        relevant = [(scope, rows) for scope, rows in per_scope if _covered(location, scope)]
        present = [rows[location] for _, rows in relevant if location in rows]
        paths = tuple(sorted({r.observed_path for r in present}))
        if present and any(_metadata(r) != (identity, size, token) for r in present):
            conflicts.add(identity)
            conflicts.update(r.physical_identity_candidate for r in present)
            status = "changed"
        elif present and len(present) != len(relevant):
            conflicts.add(identity)
            status = "conflicting"
        elif present:
            status = "located"
        elif relevant:
            status = "not_observed"
        elif any(_covered(location, i.scope) for i in inventories):
            status = "incomplete_inventory"
        else:
            status = "not_scanned"
        provisional.append(AccountedLocation(location, target, size, identity, status, paths))

    locations = tuple(AccountedLocation(r.location, r.target, r.historical_bytes, r.physical_identity,
                       "conflicting" if r.physical_identity in conflicts and r.status == "located" else r.status,
                       r.observed_paths) for r in provisional)
    grouped = defaultdict(list)
    for row in locations:
        grouped[row.location.volume_id].append(row)
    volumes = []
    for volume, rows in sorted(grouped.items()):
        historical = {r.physical_identity: r.historical_bytes for r in rows}
        located = [r for r in rows if r.status == "located"]
        observed = {r.physical_identity: r.historical_bytes for r in located}
        volumes.append(VolumeAccounting(volume, len(rows), len(historical), sum(historical.values()),
                                        len(located), len(observed), sum(observed.values())))
    if store.history() != history:
        raise ValueError("Association history changed during accounting; refresh again.")
    return ArchiveAccounting(len(history), tuple(inventories), locations, tuple(volumes))
