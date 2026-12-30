"""Generated ZIP fixtures and logical volumes only; no acquisition or writes."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import zipfile

import pytest

from game_archive_manager.library.fixture_acquisition_plan import (
    FixtureStorageRoute, GeneratedSourceArtifact, plan_fixture_acquisition,
    revalidate_fixture_acquisition,
)
from test_archive_match_catalog import library
from test_source_adapter import setup, capture, catalog, review
from test_source_selection import candidate, POLICY

STAGE = "01234567-89ab-4cde-8012-3456789abcde"
DEST = "11234567-89ab-4cde-8012-3456789abcde"
ROUTE = FixtureStorageRoute(STAGE, DEST, "fixture-download", "fixture-extraction")


def zipped(*members):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members:
            archive.writestr(name, data)
    return stream.getvalue()


@pytest.fixture
def selected(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    item = candidate(title="Game One")
    source = catalog(item)
    reviewed = review(snap, vid, source)
    artifact = GeneratedSourceArtifact(item.source_id, source.revision,
                                      item.candidate_id, zipped(("game.iso", b"generated")))
    return path, snap, source, reviewed, artifact


def plan(selected, route=ROUTE, **changes):
    _, snap, source, reviewed, artifact = selected
    return plan_fixture_acquisition(
        changes.get("reviewed", reviewed), changes.get("snapshot", snap),
        changes.get("catalog", source), changes.get("artifact", artifact),
        route, development_mode=True)


def test_exact_archive_and_member_digests_and_linked_budgets(selected):
    path, _, _, _, artifact = selected
    before = path.read_bytes()
    result = plan(selected)
    packed, expanded = len(artifact.payload), len(b"generated")
    assert result.archive_sha256 == sha256(artifact.payload).hexdigest()
    assert result.archive_bytes == packed and result.expanded_bytes == expanded
    member, = result.members
    assert (member.name, member.byte_count, member.sha256) == (
        "game.iso", expanded, sha256(b"generated").hexdigest())
    assert result.download.job_id == ROUTE.download_job_id
    assert result.extraction.job_id == ROUTE.extraction_job_id
    assert result.download.download.bytes_required == packed
    assert result.download.output.bytes_required == packed
    assert result.download.scratch.bytes_required == 0
    assert result.extraction.download.volume_id == STAGE
    assert result.extraction.download.bytes_required == 0
    assert result.extraction.output.volume_id == result.extraction.scratch.volume_id == DEST
    assert result.extraction.output.bytes_required == result.extraction.scratch.bytes_required == expanded
    assert result.combined_budgets == ((STAGE, 2 * packed), (DEST, 2 * expanded))
    assert path.read_bytes() == before


def test_shared_volume_combines_both_claims(selected):
    result = plan(selected, replace(ROUTE, destination_volume_id=STAGE))
    assert result.combined_budgets == ((STAGE, 2 * (result.archive_bytes + result.expanded_bytes)),)


def test_multi_file_formats_are_a_multiset_not_a_single_extension(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    item = candidate(title="Game One", output_formats=(".cue", ".bin"))
    source = catalog(item)
    reviewed = review(snap, vid, source)
    artifact = GeneratedSourceArtifact(item.source_id, source.revision, item.candidate_id,
                                       zipped(("track.bin", b"data"), ("track.cue", b"cue")))
    result = plan((path, snap, source, reviewed, artifact))
    assert result.expanded_bytes == 7
    assert tuple(m.name for m in result.members) == ("track.bin", "track.cue")
    for members in ((("track.bin", b"data"),),
                    (("track.bin", b"data"), ("other.bin", b"extra"), ("track.cue", b"cue"))):
        with pytest.raises(ValueError, match="formats"):
            plan((path, snap, source, reviewed, replace(artifact, payload=zipped(*members))))


@pytest.mark.parametrize("changes", [
    {"candidate_id": "other"}, {"source_id": "other"}, {"source_revision": 99},
])
def test_artifact_identity_must_match_review(selected, changes):
    with pytest.raises(ValueError, match="selected source revision"):
        plan(selected, artifact=replace(selected[-1], **changes))


@pytest.mark.parametrize("members,reason", [
    ((("game.exe", b"x"),), "formats"),
    ((("noextension", b"x"),), "extension"),
    ((("game.iso", b""),), "Empty"),
    ((("../game.iso", b"x"),), "name"),
])
def test_archive_content_not_just_declared_format(selected, members, reason):
    with pytest.raises(ValueError, match=reason):
        plan(selected, artifact=replace(selected[-1], payload=zipped(*members)))


def test_no_unique_candidate_no_plan(selected):
    _, snap, source, reviewed, artifact = selected
    vid = reviewed.selection.request.version_id
    for alternate in (catalog(), catalog(candidate("a", title="Game One"),
                                          candidate("b", title="Old Game"))):
        new_review = review(snap, vid, alternate)
        with pytest.raises(ValueError, match="unique"):
            plan(selected, catalog=alternate, reviewed=new_review)


def test_nonzip_metadata_is_not_supported_by_zip_planner(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    item = candidate(title="Game One", archive_format=".7z")
    source = catalog(item)
    reviewed = review(snap, vid, source, policy=replace(POLICY, archive_formats=(".7z",)))
    artifact = GeneratedSourceArtifact(item.source_id, source.revision, item.candidate_id,
                                      zipped(("game.iso", b"data")))
    with pytest.raises(ValueError, match="Only generated ZIP"):
        plan((path, snap, source, reviewed, artifact))


def test_changed_archive_or_route_requires_fresh_review(selected):
    _, snap, source, _, artifact = selected
    original = plan(selected)
    assert revalidate_fixture_acquisition(original, snap, source, artifact, ROUTE,
                                          development_mode=True) == original
    altered = replace(artifact, payload=zipped(("game.iso", b"different")))
    with pytest.raises(ValueError, match="changed"):
        revalidate_fixture_acquisition(original, snap, source, altered, ROUTE,
                                       development_mode=True)
    with pytest.raises(ValueError, match="changed"):
        revalidate_fixture_acquisition(original, snap, source, artifact,
                                       replace(ROUTE, destination_volume_id=STAGE),
                                       development_mode=True)


def test_changed_source_revision_is_refused(selected):
    _, snap, source, _, artifact = selected
    original = plan(selected)
    with pytest.raises(ValueError, match="changed"):
        revalidate_fixture_acquisition(original, snap, replace(source, revision=2),
                                       artifact, ROUTE, development_mode=True)


def test_validation_and_opt_in(selected):
    for value in (b"", bytearray(b"x"), "not bytes"):
        with pytest.raises(ValueError, match="immutable"):
            replace(selected[-1], payload=value)
    with pytest.raises(ValueError, match="different job"):
        replace(ROUTE, extraction_job_id=ROUTE.download_job_id)
    with pytest.raises(PermissionError):
        plan_fixture_acquisition(None, None, None, None, None, development_mode=1)
    with pytest.raises(PermissionError):
        revalidate_fixture_acquisition(None, None, None, None, None)
