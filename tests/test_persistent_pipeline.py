"""Synthetic, isolated end-to-end pipeline and recovery tests."""
import hashlib
import io
import threading
import time
import zipfile

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.persistent_pipeline import PersistentPipeline, PipelineBusy
from game_archive_manager.library.pipeline_archive import ArchiveStages, DigitalRegistration
from game_archive_manager.library.artwork_providers import (
    ArtworkResolver, CoverQuery, CoverCandidate, LibretroProvider,
    GameTDBEntry, GameTDBProvider, LaunchBoxProvider,
)
from game_archive_manager.library.authorized_transport import AccessRule, AuthorizedHTTPS


def _zip(name="generated.iso", payload=b"synthetic test data"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, payload)
    return stream.getvalue()


@pytest.fixture
def setup(tmp_path):
    db = tmp_path / "library.sqlite3"
    library = LibraryDatabase(db)
    library.initialize()
    digital = DigitalArchive(db)
    digital.initialize()
    version = library.list_versions(library.create_game("Synthetic Test", "PS2"))[0]["id"]
    staging, destination = tmp_path / "staging", tmp_path / "destination"
    staging.mkdir()
    destination.mkdir()
    return digital, version, staging, destination


def _stages(setup, payload, register=None):
    digital, _, staging, destination = setup
    return ArchiveStages(staging_root=staging, destination_root=destination,
                         open_source=lambda job: io.BytesIO(payload),
                         register=register or DigitalRegistration(digital),
                         max_download_bytes=4096, max_extracted_bytes=4096)


def test_download_extract_register_then_artwork_and_dedup(tmp_path, setup):
    digital, version, staging, destination = setup
    archive = _zip()
    stages = _stages(setup, archive)
    request = {"source": "synthetic", "expected_zip_sha256": hashlib.sha256(archive).hexdigest()}
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, request)
        assert pipeline.enqueue(version, request).job_id == job.job_id
        with pytest.raises(ValueError):
            pipeline.enqueue(version, {"source": "different"})
        with pytest.raises(PipelineBusy):
            PersistentPipeline(tmp_path / "queue.sqlite")
        assert pipeline.run_next("download", stages.download)
        assert (staging / job.job_id / "payload.zip").is_file()
        assert pipeline.run_next("extract", stages.extract)
        assert not (staging / job.job_id / "payload.zip").exists()
        assert (destination / job.job_id / "generated.iso").read_bytes() == b"synthetic test data"
        assert digital.get_record(version)["origin"] == "application"
        assert len(digital.history(version)) == 1
        assert pipeline.run_next("artwork", lambda j: {"synthetic": True})
        assert pipeline.jobs()[0].state == "complete"
        assert not pipeline.run_next("extract", stages.extract)


def test_registration_failure_preserves_zip_and_retry_recovers(tmp_path, setup):
    digital, version, staging, destination = setup
    def failed(*args):
        raise RuntimeError("synthetic registration unavailable")
    archive = _zip()
    stages = _stages(setup, archive, failed)
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].state == "failed"
        assert digital.get_record(version) is None
        assert (staging / job.job_id / "payload.zip").exists()
        pipeline.retry(job.job_id)
        pipeline.run_next("extract", _stages(setup, archive).extract)
        assert pipeline.jobs()[0].stage == "artwork"
        assert not (staging / job.job_id / "payload.zip").exists()


def test_recovery_after_extract_side_effects_before_ledger_commit(tmp_path, setup):
    digital, version, staging, _ = setup
    stages = _stages(setup, _zip())
    path = tmp_path / "queue.sqlite"
    with PersistentPipeline(path) as pipeline:
        original = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        job, _token = pipeline._claim("extract")
        result = stages.extract(job)
        assert result["registration"]["version_id"] == version
        assert not (staging / original.job_id / "payload.zip").exists()
        # Deliberately omit ledger commit to simulate process death.
    with PersistentPipeline(path) as pipeline:
        assert pipeline.jobs()[0].state == "pending"
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].stage == "artwork"
        assert len(digital.history(version)) == 1


@pytest.mark.parametrize("name", ["../escape.iso", "folder/../escape.iso", "CON.iso",
                                  "name:stream.iso", ".gam-owner.json"])
def test_unsafe_zip_retained_without_registration(tmp_path, setup, name):
    digital, version, staging, destination = setup
    stages = _stages(setup, _zip(name))
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].state == "failed"
        assert digital.get_record(version) is None
        assert (staging / job.job_id / "payload.zip").exists()
        assert sorted(p.name for p in (destination / job.job_id).iterdir()) == [".gam-owner.json"]


def test_existing_archive_is_not_replaced(tmp_path, setup):
    digital, version, staging, _ = setup
    existing = tmp_path / "existing.iso"
    existing.write_bytes(b"prior archive")
    digital.verify_file(version, existing)
    stages = _stages(setup, _zip())
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].state == "failed"
        assert existing.read_bytes() == b"prior archive"
        assert digital.get_record(version)["file_path"] == str(existing)
        assert (staging / job.job_id / "payload.zip").exists()


def test_three_workers_overlap_and_stop_finish_current(tmp_path):
    barrier = threading.Barrier(3, timeout=6)
    reached = set()
    guard = threading.Lock()
    release = threading.Event()
    def handler(stage):
        def run(job):
            with guard:
                reached.add(stage)
            barrier.wait()
            if not release.wait(6):
                raise TimeoutError("synthetic test did not release workers")
            return {"stage": stage}
        return run
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        pipeline.enqueue("one", {"source": "fixture"})
        pipeline.run_next("download", lambda j: {"d": 1})
        pipeline.run_next("extract", lambda j: {"e": 1})
        pipeline.enqueue("two", {"source": "fixture"})
        pipeline.run_next("download", lambda j: {"d": 2})
        pipeline.enqueue("three", {"source": "fixture"})
        pipeline.start({stage: handler(stage) for stage in ("download", "extract", "artwork")})
        expiry = time.monotonic() + 5
        while len(reached) < 3 and time.monotonic() < expiry:
            time.sleep(.02)
        # Stop must set the stop event before letting the handlers finish.
        stop = threading.Thread(target=pipeline.stop_after_current)
        stop.start()
        assert pipeline._stop.wait(2)
        release.set()
        stop.join(8)
        assert not stop.is_alive()
        assert reached == {"download", "extract", "artwork"}
        assert [(j.stage, j.state) for j in pipeline.jobs()] == [
            ("artwork", "complete"), ("artwork", "pending"), ("extract", "pending")]


def test_provider_exact_match_ambiguity_and_fallback():
    calls = []
    def fetch(url, *, max_bytes):
        calls.append(url)
        if url.endswith("/"):
            return b'<a href="Example%20Game%20%28USA%29.png">one</a><a href="Example%20Game%20%28Europe%29.png">two</a><a href="../bad.png">bad</a>'
        return b"synthetic"
    lib = LibretroProvider(fetch)
    resolver = ArtworkResolver([lib], fetch)
    assert resolver.retrieve(CoverQuery("Example Game", "Wii")).status == "review"
    result = resolver.retrieve(CoverQuery("Example Game", "Wii", region="USA"))
    assert result.candidate.region == "USA"
    assert result.candidate.url.endswith("Example%20Game%20%28USA%29.png")
    assert len([call for call in calls if call.endswith("/")]) == 1
    assert resolver.retrieve(CoverQuery("Example Game", "Wii", edition="Deluxe")).status == "unavailable"
    tdb = GameTDBProvider([GameTDBEntry("ABC123", "Other Game", "Wii", "USA")])
    result = ArtworkResolver([lib, tdb], fetch).retrieve(CoverQuery("Other Game", "Wii"))
    assert result.candidate.provider == "GameTDB"
    assert result.candidate.url == "https://art.gametdb.com/wii/cover/US/ABC123.png"


def test_launchbox_disabled_without_verified_access():
    item = CoverCandidate("LaunchBox", "Example", "PS2", "", "",
                          "https://images.launchbox-app.com/example.png")
    assert not LaunchBoxProvider([item]).candidates(CoverQuery("Example", "PS2"))
    assert LaunchBoxProvider([item], automated_access_verified=True).candidates(CoverQuery("Example", "PS2")) == (item,)


def test_explicit_transport_scope_blocks_escape():
    rule = AccessRule("example.invalid", "/approved/", "Synthetic test permission")
    assert rule.permits("https://example.invalid/approved/file.zip")
    for value in ("http://example.invalid/approved/file.zip",
                  "https://example.invalid.evil/approved/file.zip",
                  "https://example.invalid/approved/%2e%2e/other.zip",
                  "https://example.invalid/approved/file.zip?token=test"):
        assert not rule.permits(value)
        with pytest.raises(ValueError):
            AuthorizedHTTPS([rule]).open(value, max_bytes=9)


def test_gametdb_official_metadata_format_is_exact_and_bounded():
    xml = b'''<?xml version="1.0" encoding="UTF-8"?>
    <datafile><game name="Fixture"><id>ABC123</id><type>GameCube</type>
    <region>NTSC-U</region><locale lang="EN"><title>Fixture</title></locale></game>
    <game name="Unknown"><id>AAA111</id><type>Other</type><region>PAL</region></game></datafile>'''
    provider = GameTDBProvider.from_database_zip(_zip("wiitdb.xml", xml))
    candidates = provider.candidates(CoverQuery("Fixture", "GameCube"))
    assert len(candidates) == 1
    assert candidates[0].source_id == "ABC123"
    assert not provider.candidates(CoverQuery("Fixture", "Wii"))
    with pytest.raises(ValueError):
        GameTDBProvider.from_database_zip(_zip("wiitdb.xml", xml), max_xml_bytes=12)
    with pytest.raises(ValueError):
        GameTDBProvider.from_database_zip(_zip("wiitdb.xml", b"<!DOCTYPE datafile><datafile/>"))


def test_partial_extraction_replaced_with_fresh_verified_member(tmp_path, setup):
    digital, version, staging, destination = setup
    stages = _stages(setup, _zip())
    path = tmp_path / "queue.sqlite"
    with PersistentPipeline(path) as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        from game_archive_manager.library.pipeline_archive import _owned_directory
        output = _owned_directory(destination, job.job_id, "extract")
        (output / ".gam-payload.part").write_bytes(b"incomplete extraction")
        pipeline._claim("extract")
    with PersistentPipeline(path) as pipeline:
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].stage == "artwork"
        assert (output / "generated.iso").read_bytes() == b"synthetic test data"
        assert not (output / ".gam-payload.part").exists()
        assert not (staging / job.job_id / "payload.zip").exists()


def test_non_pipeline_sqlite_is_not_adopted(tmp_path):
    import sqlite3
    from contextlib import closing
    path = tmp_path / "unknown.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE important (value TEXT)")
        db.execute("INSERT INTO important VALUES ('preserve')")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        PersistentPipeline(path)
    assert path.read_bytes() == before

def test_live_progress_is_attempt_bound_and_never_claims_completion(tmp_path):
    seen = threading.Event()
    finish = threading.Event()
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        pipeline.enqueue("version", {"source": "fixture"})
        def download(job):
            pipeline.report_progress(job, 37, 100)
            seen.set()
            assert finish.wait(5)
            pipeline.report_progress(job, 100, 100)
            return {"verified": True}
        worker = threading.Thread(target=pipeline.run_next, args=("download", download))
        worker.start()
        assert seen.wait(5)
        active = pipeline.jobs()[0]
        assert (active.state, active.bytes_done, active.bytes_total) == ("running", 37, 100)
        finish.set()
        worker.join(9)
        assert pipeline.jobs()[0].stage == "extract"
        assert pipeline.jobs()[0].bytes_done == 0
        with pytest.raises(RuntimeError):
            pipeline.report_progress(active, 100, 100)


def _multi_zip(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, payload in entries:
            z.writestr(name, payload)
    return stream.getvalue()


def test_multi_file_manifest_recovery_and_relocation(tmp_path, setup):
    import shutil
    digital, version, staging, destination = setup
    entries = [("track/one.bin", b"track"), ("game.cue", b"cue"), ("empty.txt", b""),
               ("empty-folder/", b"")]
    stages = _stages(setup, _multi_zip(entries))
    path = tmp_path / "queue.sqlite"
    with PersistentPipeline(path) as pipeline:
        original = pipeline.enqueue(version, {"source": "synthetic"})
        assert pipeline.run_next("download", stages.download)
        job, _token = pipeline._claim("extract")
        result = stages.extract(job)
        assert result["registration"]["version_id"] == version
        assert not (staging / original.job_id / "payload.zip").exists()
        directory = destination / job.job_id / "files"
        assert (directory / "track/one.bin").read_bytes() == b"track"
        assert (directory / "empty.txt").stat().st_size == 0
        assert (directory / "empty-folder").is_dir()
        manifest = digital.get_manifest(version)
        assert manifest["kind"] == "manifest"
        assert manifest["size"] == 8
        row = digital.get_record(version)
        assert row["file_path"] == str(directory)
        assert row["sha256"] == manifest["sha256"]
        assert row["hash_matched"] is None
        with pytest.raises(ValueError, match="cannot replace"):
            digital.verify_file(version, directory / "game.cue")
        assert len(digital.history(version)) == 1
    with PersistentPipeline(path) as pipeline:
        assert pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].stage == "artwork"
        assert len(digital.history(version)) == 1
    relocated = tmp_path / "relocated"
    shutil.copytree(directory, relocated)
    (relocated / "unknown").write_text("untracked")
    with pytest.raises(ValueError, match="manifest"):
        digital.register_manifest(version, relocated, manifest, relocate_from=directory)
    (relocated / "unknown").unlink()
    digital.register_manifest(version, relocated, manifest, relocate_from=directory)
    assert digital.get_record(version)["file_path"] == str(relocated)
    assert len(digital.history(version)) == 2
    assert (directory / "game.cue").read_bytes() == b"cue"


@pytest.mark.parametrize("entries", [
    [("track", b"file"), ("track/one.bin", b"nested")],
    [("A.bin", b"one"), ("a.bin", b"two")],
    [("A/one.bin", b"one"), ("a/two.bin", b"two")],
    [("track/../evil.iso", b"one"), ("other.bin", b"two")],
])
def test_multi_file_unsafe_member_retains_zip(tmp_path, setup, entries):
    digital, version, staging, destination = setup
    stages = _stages(setup, _multi_zip(entries))
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].state == "failed"
        assert (staging / job.job_id / "payload.zip").exists()
        assert digital.get_record(version) is None
        assert sorted(p.name for p in (destination / job.job_id).iterdir()) == [".gam-owner.json"]


def test_multi_file_interrupted_partial_replaced_only_when_owned(tmp_path, setup):
    digital, version, staging, destination = setup
    stages = _stages(setup, _multi_zip([("track/one.bin", b"full"), ("game.cue", b"cue")]))
    from game_archive_manager.library.pipeline_archive import _owned_directory
    with PersistentPipeline(tmp_path / "queue.sqlite") as pipeline:
        job = pipeline.enqueue(version, {"source": "synthetic"})
        pipeline.run_next("download", stages.download)
        out = _owned_directory(destination, job.job_id, "extract")
        partial = out / ".gam-files.part"
        partial.mkdir()
        (partial / "track").mkdir()
        (partial / "track/one.bin").write_bytes(b"part")
        (partial / "unfamiliar").write_bytes(b"preserve")
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].state == "failed"
        assert (partial / "unfamiliar").read_bytes() == b"preserve"
        assert (staging / job.job_id / "payload.zip").exists()
        (partial / "unfamiliar").unlink()
        pipeline.retry(job.job_id)
        pipeline.run_next("extract", stages.extract)
        assert pipeline.jobs()[0].stage == "artwork"
        assert not partial.exists()
        assert (out / "files/track/one.bin").read_bytes() == b"full"

def test_libretro_official_repository_fallback_is_bounded_and_cached():
    import json
    from urllib.error import HTTPError
    calls = []
    tree_id = "a" * 40
    def fetch(url, *, max_bytes):
        calls.append(url)
        if "thumbnails.libretro.com" in url:
            raise HTTPError(url, 404, "unavailable", {}, None)
        if url.endswith("/master"):
            return json.dumps({"truncated":False,"tree":[
                {"path":"Named_Boxarts","type":"tree","sha":tree_id}
            ]}).encode()
        if url.endswith(tree_id):
            return json.dumps({"truncated":False,"tree":[
                {"path":"Example (USA, Europe).png","type":"blob","size":100},
                {"path":"Other (Europe) (En,Fr).png","type":"blob","size":100},
                {"path":"Example (USA) (Demo).png","type":"blob","size":100},
                {"path":"../unsafe.png","type":"blob","size":100},
                {"path":"bad\\\\name.png","type":"blob","size":100},
            ]}).encode()
        assert url.startswith("https://raw.githubusercontent.com/libretro-thumbnails/")
        return b"synthetic image"
    provider = LibretroProvider(fetch)
    resolver = ArtworkResolver([provider],fetch)
    result = resolver.retrieve(CoverQuery("Example","GBA",region="USA"))
    assert result.candidate is not None
    assert result.candidate.region == "USA, Europe"
    assert result.candidate.url.endswith("Example%20%28USA%2C%20Europe%29.png")
    assert resolver.retrieve(CoverQuery("Other","GBA",region="Europe")).candidate is not None
    assert len(provider.candidates(CoverQuery("Example","GBA"))) == 3
    assert len([url for url in calls if "api.github.com" in url]) == 2

def test_gametdb_online_index_matches_real_empty_wii_type_lazily():
    from game_archive_manager.library.artwork_providers import OnlineGameTDBProvider
    xml = b"""<datafile>
      <game name="Fixture"><id>ABC123</id><type></type><region>NTSC-U</region>
      <locale lang="EN"><title>Fixture</title></locale></game>
      <game name="Other"><id>DEF123</id><type>WiiWare</type><region>NTSC-U</region>
      <locale lang="EN"><title>Other</title></locale></game>
      <game name="Unknown"><id>GHI123</id><region>NTSC-U</region></game>
    </datafile>"""
    calls = []
    def fetch(url, *, max_bytes):
        calls.append(url)
        return _zip("wiitdb.xml", xml) if url.endswith("wiitdb.zip") else b"cover"
    provider = OnlineGameTDBProvider(fetch)
    resolver = ArtworkResolver([provider], fetch)
    assert resolver.retrieve(CoverQuery("Fixture", "PS2")).candidate is None
    assert not calls
    result = resolver.retrieve(CoverQuery("Fixture", "Wii", region="USA"))
    assert result.candidate.source_id == "ABC123"
    assert resolver.retrieve(CoverQuery("Other", "Wii")).candidate is None
    assert resolver.retrieve(CoverQuery("Unknown", "Wii")).candidate is None
    assert calls.count(provider.DATABASE_URL) == 1
    rule = AccessRule("www.gametdb.com", "/wiitdb.zip", "Official public metadata")
    assert rule.permits(provider.DATABASE_URL)
    assert not rule.permits(provider.DATABASE_URL + ".other")
    assert not rule.permits(provider.DATABASE_URL + "?arbitrary=1")

def test_pause_only_one_stage_finishes_current_and_persists(tmp_path):
    path=tmp_path/"queue.sqlite"
    entered=threading.Event()
    release=threading.Event()
    def extract(job):
        entered.set()
        assert release.wait(5)
        return {"extract":True}
    with PersistentPipeline(path) as pipeline:
        pipeline.enqueue("one",{"source":"fixture"})
        pipeline.run_next("download",lambda j:{"download":True})
        pipeline.enqueue("two",{"source":"fixture"})
        pipeline.run_next("download",lambda j:{"download":True})
        worker=threading.Thread(target=lambda:pipeline.run_next("extract",extract))
        worker.start()
        assert entered.wait(3)
        pipeline.set_stage_paused("extract",True)
        release.set()
        worker.join(5)
        assert not worker.is_alive()
        assert not pipeline.run_next("extract",lambda j:pytest.fail("paused stage claimed"))
        assert pipeline.run_next("artwork",lambda j:{"artwork":True})
        assert pipeline.jobs()[0].state=="complete"
        assert pipeline.jobs()[1].stage=="extract"
    with PersistentPipeline(path) as pipeline:
        assert pipeline.paused_stages()==("extract",)
        assert not pipeline.run_next("extract",lambda j:pytest.fail("lost persisted pause"))
        pipeline.set_stage_paused("extract",False)
        assert pipeline.run_next("extract",lambda j:{"extract":True})
        assert pipeline.paused_stages()==()
