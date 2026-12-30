"""Explicit manual mappings retain automatic evidence and durable review history."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import pytest

from game_archive_manager.library.archive_association_review import ArchiveReviewSession
from game_archive_manager.library.archive_inventory import InventoryScope, inventory_archives
from game_archive_manager.library.archive_match_catalog import read_match_catalog
from game_archive_manager.library.archive_path_evidence import PathMetadata
from game_archive_manager.library.archive_storage_accounting import AccountingRequest, account_archive_storage
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.package_database import _create_tables
from game_archive_manager.library.persistent_archive_associations import PersistentArchiveAssociations, _decode, _encode

VOL = "01234567-89ab-4cde-8012-3456789abcde"
SCOPE = InventoryScope("D:\\Archive", VOL, (".iso",))


class Provider:
    def __init__(self, names=("Unknown.iso",)):
        self.names = names
        self.size = 12
        self.shared = False

    def root_volume_id(self, root):
        return VOL

    def children(self, directory):
        yield from self.names

    def inspect_component(self, path):
        if path in ("D:\\", SCOPE.directory):
            return PathMetadata(VOL, path, "directory", False)
        return PathMetadata(VOL, "shared" if self.shared else path, "file", False, self.size, "stamp")


def view():
    return reconcile_volumes((), VolumeSnapshot((VolumeObservation(VOL, ("D:\\",)),), True))


@pytest.fixture
def fixture(tmp_path):
    path = tmp_path.resolve() / "Library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Game", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    deluxe = lib.add_version(gid, "PS2", "Deluxe")
    portable = lib.add_version(gid, "PSP")
    other = lib.create_game("Other", "PS2")
    other_vid = lib.list_versions(other)[0]["id"]
    with closing(sqlite3.connect(path)) as db, db:
        _create_tables(db)
        db.execute("INSERT INTO archive_packages VALUES ('p','Collection','PS2','explicit_column_c','unknown','fixture','source.csv','[]')")
        for i, member in enumerate((vid, other_vid)):
            db.execute("INSERT INTO archive_package_members VALUES ('p',?,?, '')", (member, i+1))
    store = PersistentArchiveAssociations.create(tmp_path.resolve(), path, "synthetic-manual",
                                                development_mode=True)
    yield store, vid, deluxe, portable, other_vid
    store.close()


def session(store, provider):
    inv = inventory_archives(view(), SCOPE, provider=provider, authorized=True)
    return ArchiveReviewSession(inv, read_match_catalog(store.store.library_path), platform="PS2")


def choose(s, target_id, kind="version"):
    return next(t for t in s.manual_targets if t.target_id == target_id and t.kind == kind)


def manual(s, target_id, name="Unknown.iso", kind="version"):
    return s.approve_manual(SCOPE.directory + "\\" + name, choose(s, target_id, kind),
                            reason="Owner identified fixture", confirmed=True)


def save(store, s, p):
    return store.confirm(store.preview(s), view=view(), provider=p, inventory_authorized=True, confirmed=True)


def test_unmatched_manual_version_saved_and_reopened(fixture):
    store, vid, deluxe, portable, other = fixture
    p = Provider()
    s = session(store, p)
    assert s.items[0].match.status == "unmatched"
    assert not s.items[0].match.suggestions
    assert {t.target_id for t in s.manual_targets} == {vid, deluxe, other, "p"}
    assert portable not in {t.target_id for t in s.manual_targets}
    d = manual(s, deluxe)
    assert d.action == "manual_approve" and d.target.edition == "Deluxe"
    result = save(store, s, p)
    assert result.saved.plan.approvals == (d,)
    assert result.saved.plan.report.matches[0].status == "unmatched"
    opened = PersistentArchiveAssociations.open(store.store, store.store.scope, development_mode=True)
    try:
        assert opened.history() == (result.saved,)
        r = account_archive_storage(opened, view=view(), requests=(AccountingRequest(SCOPE, p),),
                                    inventory_authorized=True)
        assert r.observed_version_ids == (deluxe,) and r.observed_logical_bytes == 12
    finally:
        opened.close()


def test_manual_correction_keeps_automatic_suggestions(fixture):
    store, vid, deluxe, portable, other = fixture
    s = session(store, Provider(("Game.iso",)))
    match = s.items[0].match
    assert match.status == "ambiguous"
    manual(s, other, "Game.iso")
    assert s.items[0].match is match
    assert {x.target.target_id for x in match.suggestions} == {vid, deluxe}
    assert s.preview().approvals[0].target.target_id == other


def test_manual_package_is_one_target_and_members_remain_distinct(fixture):
    store, vid, _, _, other = fixture
    p = Provider()
    s = session(store, p)
    manual(s, "p", kind="package")
    result = save(store, s, p)
    assert set(result.saved.plan.approvals[0].target.member_version_ids) == {vid, other}
    report = account_archive_storage(store, view=view(), requests=(AccountingRequest(SCOPE, p),),
                                     inventory_authorized=True)
    assert report.observed_unique_files == 1 and report.observed_logical_bytes == 12
    assert set(report.observed_version_ids) == {vid, other}


@pytest.mark.parametrize("gate", [False, None, 1])
def test_manual_approval_requires_explicit_confirmation(fixture, gate):
    store, vid, *_ = fixture
    s = session(store, Provider())
    with pytest.raises(PermissionError):
        s.approve_manual(s.items[0].match.archive.observed_path, choose(s, vid),
                         reason="Reviewed", confirmed=gate)
    assert s.pending_count == 1


def test_forged_and_foreign_session_targets_refused(fixture):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    path = s.items[0].match.archive.observed_path
    target = choose(s, vid)
    for wrong in (replace(target), choose(session(store, p), vid), replace(target, platform="PSP")):
        with pytest.raises(ValueError, match="exact manual target"):
            s.approve_manual(path, wrong, reason="Reviewed", confirmed=True)
    assert s.pending_count == 1


def test_exact_path_and_nonblank_reason_required(fixture):
    store, vid, *_ = fixture
    s = session(store, Provider())
    path = s.items[0].match.archive.observed_path
    for bad in ("", " ", "bad\x00", None):
        with pytest.raises(ValueError, match="reason"):
            s.approve_manual(path, choose(s, vid), reason=bad, confirmed=True)
    with pytest.raises(ValueError, match="exact item"):
        s.approve_manual(path.lower(), choose(s, vid), reason="Reviewed", confirmed=True)


def test_manual_decision_invalidates_prior_preview(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    preview = store.preview(s)
    manual(s, deluxe)
    with pytest.raises(ValueError, match="stale"):
        store.confirm(preview, view=view(), provider=p, inventory_authorized=True, confirmed=True)
    assert not store.history()


def test_catalog_change_refuses_manual_save(fixture):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    preview = store.preview(s)
    with closing(sqlite3.connect(store.store.library_path)) as db, db:
        db.execute("UPDATE games SET title='Renamed' WHERE title='Game'")
    with pytest.raises(ValueError, match="catalog evidence changed"):
        store.confirm(preview, view=view(), provider=p, inventory_authorized=True, confirmed=True)
    assert not store.history()


def test_inventory_change_refuses_manual_save(fixture):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    preview = store.preview(s)
    p.size = 13
    with pytest.raises(ValueError, match="evidence changed"):
        store.confirm(preview, view=view(), provider=p, inventory_authorized=True, confirmed=True)
    assert not store.history()


def test_manual_cannot_replace_prior_association(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    other = session(store, p)
    manual(other, deluxe)
    with pytest.raises(ValueError, match="Existing archive location conflicts"):
        store.preview(other)
    assert len(store.history()) == 1


def test_mixed_automatic_manual_shared_file_conflicts(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider(("Game.iso", "Unknown.iso"))
    p.shared = True
    s = session(store, p)
    match = next(i.match for i in s.items if i.match.filename == "Game.iso")
    target = next(x.target for x in match.suggestions if x.target.target_id == vid)
    s.approve(match.archive.observed_path, target, reason="Reviewed", confirmed=True)
    manual(s, deluxe)
    with pytest.raises(ValueError, match="Conflicting targets"):
        s.preview()
    manual(s, vid)
    assert len(s.preview().approvals) == 2


def test_automatic_history_encoding_unchanged_and_manual_replay_validated(fixture):
    store, vid, *_ = fixture
    s = session(store, Provider(("Game.iso",)))
    item = s.items[0]
    s.approve(item.match.archive.observed_path, item.match.suggestions[0].target,
              reason="Reviewed", confirmed=True)
    old = s.preview()
    encoded = _encode(old)
    assert json.loads(encoded)["decisions"][0]["action"] == "approve"
    assert _decode(encoded) == old and _encode(_decode(encoded)) == encoded
    s = session(store, Provider())
    manual(s, vid)
    plan = s.preview()
    encoded = _encode(plan)
    assert _decode(encoded) == plan
    data = json.loads(encoded)
    data["decisions"][0]["target"]["target_id"] = "missing"
    with pytest.raises(ValueError, match="Invalid stored"):
        _decode(json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True))


def test_manual_target_kind_not_inferred_from_id(fixture):
    store, _, *_ = fixture
    s = session(store, Provider())
    with pytest.raises(ValueError, match="exact manual target"):
        s.approve_manual(s.items[0].match.archive.observed_path, replace(choose(s, "p", "package"), kind="version"),
                         reason="Reviewed", confirmed=True)


def test_unregister_offline_preserves_original_review_and_backup(fixture, monkeypatch):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    original = save(store, s, p).saved
    location = store.registered_locations()[0]
    before = store.store.library_path.read_bytes()
    preview = store.preview_reconciliation(location, reason="Offline archive no longer registered")
    assert preview.plan.action == "remove" and preview.plan.previous.target.target_id == vid
    assert store.history() == (original,)
    def forbidden(*args):
        raise AssertionError("Unregister must not probe archives or refresh catalog")
    monkeypatch.setattr(store, "_refresh", forbidden)
    monkeypatch.setattr(store, "_catalog", forbidden)
    result = store.confirm_reconciliation(preview, confirmed=True)
    assert result.saved.revision == 2 and result.backup_path.is_file()
    assert store.history() == (original, result.saved)
    assert not store.registered_locations()
    assert store.store.library_path.read_bytes() == before
    with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM review_history").fetchone() == (1,)
    reopened = PersistentArchiveAssociations.open(store.store, store.store.scope, development_mode=True)
    try:
        assert reopened.history() == (original, result.saved)
        assert not reopened.registered_locations()
    finally:
        reopened.close()


def test_replace_exact_registered_target_and_account_only_active(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    original = save(store, s, p).saved
    location = store.registered_locations()[0]
    replacement = session(store, p)
    manual(replacement, deluxe)
    preview = store.preview_reconciliation(location, reason="Correct edition", replacement_session=replacement)
    assert preview.plan.action == "replace"
    assert preview.plan.previous.target.target_id == vid
    result = store.confirm_reconciliation(preview, confirmed=True, view=view(), provider=p,
                                          inventory_authorized=True)
    assert replacement.closed and result.saved.plan.replacement.approvals[0].target.target_id == deluxe
    assert store.history() == (original, result.saved)
    r = account_archive_storage(store, view=view(), requests=(AccountingRequest(SCOPE, p),),
                                inventory_authorized=True)
    assert r.observed_version_ids == (deluxe,) and r.observed_logical_bytes == 12
    removal = store.preview_reconciliation(location, reason="Unregister")
    store.confirm_reconciliation(removal, confirmed=True)
    r = account_archive_storage(store, view=view(), requests=(AccountingRequest(SCOPE, p),),
                                inventory_authorized=True)
    assert not r.locations and r.observed_logical_bytes == r.historical_logical_bytes == 0
    assert len(store.history()) == 3
    # A previously removed location may be explicitly registered again.
    again = session(store, p)
    manual(again, vid)
    save(store, again, p)
    assert store.registered_locations() == (location,)


@pytest.mark.parametrize("change", ["file", "catalog", "decision"])
def test_replacement_stale_evidence_refused(fixture, change):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    replacement = session(store, p)
    manual(replacement, deluxe)
    preview = store.preview_reconciliation(store.registered_locations()[0], reason="Correction",
                                           replacement_session=replacement)
    if change == "file":
        p.size = 13
    elif change == "catalog":
        with closing(sqlite3.connect(store.store.library_path)) as db, db:
            db.execute("UPDATE games SET title='Changed' WHERE title='Game'")
    else:
        replacement.skip(replacement.items[0].match.archive.observed_path, reason="Reconsider")
    with pytest.raises(ValueError, match="evidence changed|stale"):
        store.confirm_reconciliation(preview, confirmed=True, view=view(), provider=p,
                                     inventory_authorized=True)
    assert len(store.history()) == 1


def test_reconciliation_gates_and_preview_type_separation(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    location = store.registered_locations()[0]
    removal = store.preview_reconciliation(location, reason="Unregister")
    with pytest.raises(PermissionError):
        store.confirm_reconciliation(removal, confirmed=1)
    with pytest.raises(ValueError, match="does not accept"):
        store.confirm_reconciliation(removal, confirmed=True, view=view())
    with pytest.raises(ValueError, match="current issued"):
        store.confirm(removal, confirmed=True, inventory_authorized=True, view=view(), provider=p)
    with pytest.raises(ValueError, match="current issued"):
        store.confirm_reconciliation(replace(removal), confirmed=True)
    replacement = session(store, p)
    manual(replacement, deluxe)
    preview = store.preview_reconciliation(location, reason="Correction", replacement_session=replacement)
    with pytest.raises(ValueError, match="current issued"):
        store.confirm_reconciliation(removal, confirmed=True)
    with pytest.raises(PermissionError):
        store.confirm_reconciliation(preview, confirmed=True)
    assert len(store.history()) == 1


def test_replacement_requires_exact_location_and_single_changed_approval(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    location = store.registered_locations()[0]
    unchanged = session(store, p)
    manual(unchanged, vid)
    with pytest.raises(ValueError, match="must change"):
        store.preview_reconciliation(location, reason="No change", replacement_session=unchanged)
    wrong = session(store, Provider(("Different.iso",)))
    manual(wrong, deluxe, "Different.iso")
    with pytest.raises(ValueError, match="exact registered location"):
        store.preview_reconciliation(location, reason="Wrong path", replacement_session=wrong)
    both = session(store, Provider(("Unknown.iso", "Different.iso")))
    manual(both, deluxe)
    manual(both, deluxe, "Different.iso")
    with pytest.raises(ValueError, match="exactly one"):
        store.preview_reconciliation(location, reason="Too many", replacement_session=both)


def test_shared_file_requires_explicit_reconciliation_of_aliases(fixture):
    store, vid, deluxe, *_ = fixture
    p = Provider(("Unknown.iso", "Second.iso"))
    p.shared = True
    s = session(store, p)
    manual(s, vid)
    manual(s, vid, "Second.iso")
    save(store, s, p)
    locations = {loc.relative_path.rsplit("\\", 1)[-1]: loc for loc in store.registered_locations()}
    replacement = session(store, p)
    manual(replacement, deluxe)
    replacement.skip(SCOPE.directory + "\\Second.iso", reason="Other alias")
    with pytest.raises(ValueError, match="Existing physical file conflicts"):
        store.preview_reconciliation(locations["Unknown.iso"], reason="Correction", replacement_session=replacement)
    store.confirm_reconciliation(store.preview_reconciliation(locations["Second.iso"], reason="Unregister alias"),
                                 confirmed=True)
    preview = store.preview_reconciliation(locations["Unknown.iso"], reason="Correction",
                                           replacement_session=replacement)
    store.confirm_reconciliation(preview, confirmed=True, view=view(), provider=p,
                                 inventory_authorized=True)
    assert len(store.registered_locations()) == 1


def test_reconciliation_history_change_and_rollback(fixture, monkeypatch):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    location = store.registered_locations()[0]
    first = store.preview_reconciliation(location, reason="Unregister")
    other = PersistentArchiveAssociations.open(store.store, store.store.scope, development_mode=True)
    try:
        other.confirm_reconciliation(other.preview_reconciliation(location, reason="Other review"), confirmed=True)
    finally:
        other.close()
    with pytest.raises(ValueError, match="history changed"):
        store.confirm_reconciliation(first, confirmed=True)
    with pytest.raises(ValueError, match="not actively registered"):
        store.preview_reconciliation(location, reason="Already removed")
    again = session(store, p)
    manual(again, vid)
    save(store, again, p)
    prior = store.history()
    preview = store.preview_reconciliation(location, reason="Rollback")
    original_read = store._read
    def fail(db):
        rows = original_read(db)
        if len(rows) > len(prior):
            raise ValueError("synthetic post-insert failure")
        return rows
    monkeypatch.setattr(store, "_read", fail)
    with pytest.raises(ValueError, match="post-insert"):
        store.confirm_reconciliation(preview, confirmed=True)
    assert store.history() == prior and store.registered_locations() == (location,)


def test_tampered_prior_association_rejected_on_reopen(fixture):
    store, vid, *_ = fixture
    p = Provider()
    s = session(store, p)
    manual(s, vid)
    save(store, s, p)
    location = store.registered_locations()[0]
    result = store.confirm_reconciliation(store.preview_reconciliation(location, reason="Unregister"),
                                          confirmed=True)
    data = json.loads(_encode(result.saved.plan))
    data["previous"]["size_bytes"] += 1
    with closing(sqlite3.connect(store.store.path)) as db, db:
        db.execute("UPDATE review_history SET payload_json=? WHERE revision=2",
                   (json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True),))
    with pytest.raises(ValueError, match="Previous active association"):
        PersistentArchiveAssociations.open(store.store, store.store.scope, development_mode=True)
