"""Pure in-memory review tests, no real archive or database access."""
from dataclasses import replace

import pytest

from game_archive_manager.library.archive_association_review import ArchiveReviewSession
from game_archive_manager.library.archive_inventory import ArchiveInventory, InventoryScope
from game_archive_manager.library.archive_match_catalog import LibraryMatchCatalog
from game_archive_manager.library.archive_matching import MatchCatalog, PackageName, VersionName
from game_archive_manager.library.archive_path_evidence import LocatedArchiveEvidence
from game_archive_manager.library.drive_identity import ArchiveLocation

VOL = "01234567-89ab-4cde-8012-3456789abcde"
SCOPE = InventoryScope("D:\\Archive", VOL, (".iso", ".zip"))
V1 = VersionName("g1", "v1", "Game", "PS2")
V2 = VersionName("g1", "v2", "Game", "PS2", "Deluxe")
V3 = VersionName("g3", "v3", "Other", "PS2")
PKG = PackageName("p", "Collection", "PS2", ("v1", "v3"))


def evidence(name, identity=None):
    rel = "Archive\\" + name
    return LocatedArchiveEvidence(ArchiveLocation(VOL, rel), "D:\\" + rel,
                                  identity or name, 123, "stamp")


def inventory(*names):
    return ArchiveInventory(SCOPE, tuple(evidence(n) for n in names), (), len(names), True)


def snapshot(*versions, packages=()):
    return LibraryMatchCatalog(MatchCatalog(versions, (), packages), False, bool(packages), (), ())


@pytest.fixture
def review():
    inv = inventory("Game.iso", "Collection.zip", "Unknown.iso")
    snap = snapshot(V1, V2, V3, packages=(PKG,))
    return ArchiveReviewSession(inv, snap, platform="PS2"), inv, snap


def row(session, name):
    return next(i for i in session.items if i.match.filename == name)


def approve(session, name, target_id):
    item = row(session, name)
    target = next(s.target for s in item.match.suggestions if s.target.target_id == target_id)
    return session.approve(item.match.archive.observed_path, target, reason="Reviewed", confirmed=True)


def decide_all(session):
    approve(session, "Game.iso", "v2")
    approve(session, "Collection.zip", "p")
    session.defer(row(session, "Unknown.iso").match.archive.observed_path, reason="Identify later")


def test_initial_items_are_pending_and_have_no_default_approval(review):
    session, _, _ = review
    assert session.pending_count == 3
    assert all(item.decision is None for item in session.items)
    assert row(session, "Game.iso").match.status == "ambiguous"
    assert row(session, "Collection.zip").match.status == "exact"
    assert row(session, "Unknown.iso").match.status == "unmatched"
    with pytest.raises(ValueError, match="explicit decision"):
        session.preview()


@pytest.mark.parametrize("gate", [False, 1, None])
def test_approval_requires_explicit_boolean(review, gate):
    session, _, _ = review
    item = row(session, "Game.iso")
    with pytest.raises(PermissionError):
        session.approve(item.match.archive.observed_path, item.match.suggestions[0].target,
                        reason="Reviewed", confirmed=gate)
    assert session.pending_count == 3


def test_cannot_approve_forged_or_other_item_target(review):
    session, _, _ = review
    game = row(session, "Game.iso")
    package = row(session, "Collection.zip")
    for target in (replace(game.match.suggestions[0].target), package.match.suggestions[0].target):
        with pytest.raises(ValueError, match="exact suggestion"):
            session.approve(game.match.archive.observed_path, target, reason="review", confirmed=True)
    with pytest.raises(ValueError, match="exact suggestion"):
        session.approve(row(session, "Unknown.iso").match.archive.observed_path,
                        game.match.suggestions[0].target, reason="review", confirmed=True)


def test_review_requires_exact_path_and_nonblank_reason(review):
    session, _, _ = review
    path = row(session, "Game.iso").match.archive.observed_path
    for bad in ("", "  ", None, "reason\x00"):
        with pytest.raises(ValueError, match="reason"):
            session.skip(path, reason=bad)
    for bad in (path.lower(), "D:\\Outside\\Game.iso"):
        with pytest.raises(ValueError, match="exact item"):
            session.defer(bad, reason="later")
    assert session.pending_count == 3


def test_preview_preserves_distinct_package_and_version_approvals(review):
    session, inv, snap = review
    decide_all(session)
    plan = session.preview()
    assert plan.inventory is inv and plan.snapshot is snap
    assert session.pending_count == 0
    assert {d.target.kind for d in plan.approvals} == {"package", "version"}
    pkg = next(d.target for d in plan.approvals if d.target.kind == "package")
    assert pkg.target_id == "p" and pkg.member_version_ids == ("v1", "v3")
    assert next(d.target for d in plan.approvals if d.target.kind == "version").edition == "Deluxe"
    assert next(d for d in plan.decisions if d.action == "defer").reason == "Identify later"
    assert not hasattr(plan, "verified")


def test_skip_defer_and_clear_replace_decisions(review):
    session, _, _ = review
    path = row(session, "Game.iso").match.archive.observed_path
    approve(session, "Game.iso", "v1")
    session.skip(path, reason="Not needed")
    assert row(session, "Game.iso").decision.action == "skip"
    assert row(session, "Game.iso").decision.target is None
    session.defer(path, reason="Later")
    assert row(session, "Game.iso").decision.action == "defer"
    session.clear(path)
    assert session.pending_count == 3


@pytest.mark.parametrize("change", ["edit", "clear", "preview"])
def test_preview_invalidated_after_review_changes(review, change):
    session, inv, snap = review
    decide_all(session)
    plan = session.preview()
    path = row(session, "Game.iso").match.archive.observed_path
    if change == "edit":
        session.skip(path, reason="Changed mind")
    elif change == "clear":
        session.clear(path)
    else:
        session.preview()
    with pytest.raises(ValueError, match="stale"):
        session.finalize(plan, fresh_inventory=inv, fresh_snapshot=snap, confirmed=True)


def test_foreign_or_copied_preview_refused(review):
    session, inv, snap = review
    decide_all(session)
    plan = session.preview()
    another = ArchiveReviewSession(inv, snap, platform="PS2")
    decide_all(another)
    for wrong in (replace(plan), another.preview()):
        with pytest.raises(ValueError, match="stale"):
            session.finalize(wrong, fresh_inventory=inv, fresh_snapshot=snap, confirmed=True)


@pytest.mark.parametrize("change", ["size", "file_id", "modified_token", "missing", "incomplete",
                                   "scope", "title", "new_version", "package", "optional"])
def test_changed_observations_refuse_finalization(review, change):
    session, inv, snap = review
    decide_all(session)
    plan = session.preview()
    if change in ("size", "file_id", "modified_token"):
        field = "size_bytes" if change == "size" else change
        val = 124 if change == "size" else "replacement"
        inv = replace(inv, candidates=(replace(inv.candidates[0], **{field: val}), *inv.candidates[1:]))
    elif change == "missing":
        inv = replace(inv, candidates=inv.candidates[1:])
    elif change == "incomplete":
        inv = replace(inv, complete=False)
    elif change == "scope":
        inv = replace(inv, scope=replace(SCOPE, max_entries=1))
    elif change == "title":
        snap = snapshot(replace(V1, title="Changed"), replace(V2, title="Changed"), V3, packages=(PKG,))
    elif change == "new_version":
        snap = snapshot(V1, V2, V3, VersionName("g1","v4","Game","PS2","Other"), packages=(PKG,))
    elif change == "package":
        snap = snapshot(V1, V2, V3, packages=(replace(PKG, member_version_ids=("v2", "v3")),))
    else:
        snap = replace(snap, aliases_available=True)
    with pytest.raises(ValueError, match="evidence changed"):
        session.finalize(plan, fresh_inventory=inv, fresh_snapshot=snap, confirmed=True)
    assert not session.closed


def test_finalize_explicit_once_and_no_persistence(review):
    session, inv, snap = review
    decide_all(session)
    plan = session.preview()
    with pytest.raises(PermissionError):
        session.finalize(plan, fresh_inventory=inv, fresh_snapshot=snap, confirmed=1)
    assert session.finalize(plan, fresh_inventory=replace(inv), fresh_snapshot=replace(snap),
                            confirmed=True) is plan
    assert session.closed
    for action in (session.preview, lambda: session.clear(plan.decisions[0].path),
                   lambda: session.finalize(plan, fresh_inventory=inv, fresh_snapshot=snap, confirmed=True)):
        with pytest.raises(ValueError, match="closed"):
            action()


def test_shared_physical_file_same_target_allowed():
    inv = inventory("Game.iso", "Game.zip")
    inv = replace(inv, candidates=tuple(replace(e, file_id="shared") for e in inv.candidates))
    session = ArchiveReviewSession(inv, snapshot(V1), platform="PS2")
    approve(session, "Game.iso", "v1")
    approve(session, "Game.zip", "v1")
    assert len(session.preview().approvals) == 2


def test_shared_physical_file_conflicting_targets_refused():
    inv = inventory("Game.iso", "Other.iso")
    inv = replace(inv, candidates=tuple(replace(e, file_id="shared") for e in inv.candidates))
    session = ArchiveReviewSession(inv, snapshot(V1, V3), platform="PS2")
    approve(session, "Game.iso", "v1")
    approve(session, "Other.iso", "v3")
    with pytest.raises(ValueError, match="Conflicting targets"):
        session.preview()


def test_shared_metadata_conflict_even_when_skipped():
    inv = inventory("Game.iso", "Game.zip")
    inv = replace(inv, candidates=(replace(inv.candidates[0], file_id="shared"),
                                   replace(inv.candidates[1], file_id="shared", size_bytes=5)))
    session = ArchiveReviewSession(inv, snapshot(V1), platform="PS2")
    approve(session, "Game.iso", "v1")
    session.skip(row(session, "Game.zip").match.archive.observed_path, reason="Skip")
    with pytest.raises(ValueError, match="Conflicting metadata"):
        session.preview()


def test_incomplete_inventory_refused_and_empty_review_is_noop():
    with pytest.raises(ValueError, match="Complete reviewable"):
        ArchiveReviewSession(replace(inventory("Game.iso"), complete=False), snapshot(V1), platform="PS2")
    inv, snap = inventory(), snapshot(V1)
    session = ArchiveReviewSession(inv, snap, platform="PS2")
    plan = session.preview()
    assert not plan.approvals and not plan.decisions
    assert session.finalize(plan, fresh_inventory=inv, fresh_snapshot=snap, confirmed=True) is plan
