"""Independent Digital Archive tests against the real library interfaces."""

from hashlib import sha256

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.digital import DigitalArchive


@pytest.fixture
def archive(tmp_path):
    db_path = tmp_path / "library.sqlite3"
    library = LibraryDatabase(db_path)
    library.initialize()
    physical = PhysicalCollection(db_path)
    physical.initialize()
    digital = DigitalArchive(db_path)
    digital.initialize()
    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]
    return library, physical, digital, version_id, tmp_path, db_path


def test_missing_base_database_is_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        DigitalArchive(tmp_path / "missing.sqlite3").initialize()


def test_initialization_is_repeatable_without_data_loss(archive):
    _, _, digital, version_id, _, _ = archive
    digital.mark_imported_verified(version_id)
    digital.initialize()
    assert digital.get_record(version_id)["origin"] == "imported"


def test_unverified_versions_have_no_record(archive):
    _, _, digital, version_id, _, _ = archive
    assert digital.get_record(version_id) is None
    assert digital.list_verified() == []


def test_imported_verified_does_not_invent_metadata(archive):
    _, _, digital, version_id, _, _ = archive
    assert digital.mark_imported_verified(version_id) is True
    record = digital.get_record(version_id)
    assert record["status"] == "Verified"
    assert record["origin"] == "imported"
    for key in ("file_path", "size_bytes", "sha256", "verified_at", "archived_at", "hash_matched"):
        assert record[key] is None


def test_reimport_is_idempotent(archive):
    _, _, digital, version_id, _, _ = archive
    digital.mark_imported_verified(version_id)
    assert digital.mark_imported_verified(version_id) is False
    assert len(digital.history(version_id)) == 1


def test_missing_version_is_rejected_without_creating_records(archive):
    _, _, digital, _, _, _ = archive
    with pytest.raises(ValueError):
        digital.mark_imported_verified("nonexistent-version")
    assert digital.list_verified() == []


def test_console_versions_are_independent(archive):
    library, _, digital, version_id, _, _ = archive
    game_id = library.list_games()[0]["id"]
    gamecube_version = library.add_version(game_id, "GameCube")
    digital.mark_imported_verified(gamecube_version)
    assert digital.get_record(version_id) is None
    assert digital.get_record(gamecube_version)["origin"] == "imported"


def test_verify_file_records_actual_bytes_and_expected_hash(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    file = tmp_path / "example.iso"
    payload = b"test game contents - temporary test only"
    file.write_bytes(payload)
    expected = sha256(payload).hexdigest()
    result = digital.verify_file(version_id, file, expected_sha256=expected.upper())
    assert result["status"] == "Verified"
    assert result["origin"] == "application"
    assert result["sha256"] == expected
    assert result["size_bytes"] == len(payload)
    assert result["hash_matched"] == 1
    assert result["verified_at"] is not None
    assert result["archived_at"] is None  # A hash check is not an archival operation.
    assert file.read_bytes() == payload


def test_hash_without_trusted_reference_is_not_claimed_as_match(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    result = digital.verify_file(version_id, file)
    assert result["sha256"] == sha256(b"test file").hexdigest()
    assert result["hash_matched"] is None


def test_wrong_hash_preserves_existing_imported_status(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    digital.mark_imported_verified(version_id)
    with pytest.raises(ValueError, match="does not match"):
        digital.verify_file(version_id, file, "0" * 64)
    assert digital.get_record(version_id)["origin"] == "imported"
    assert len(digital.history(version_id)) == 1


def test_bad_expected_hash_does_not_change_records(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    with pytest.raises(ValueError, match="64 hexadecimal"):
        digital.verify_file(version_id, file, "not-valid")
    assert digital.get_record(version_id) is None


def test_missing_file_does_not_change_records(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    with pytest.raises(FileNotFoundError):
        digital.verify_file(version_id, tmp_path / "missing.iso")
    assert digital.get_record(version_id) is None


def test_directory_is_not_a_verified_file(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    with pytest.raises(ValueError, match="regular file"):
        digital.verify_file(version_id, tmp_path)


def test_empty_file_is_not_verified(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    file = tmp_path / "empty.iso"
    file.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        digital.verify_file(version_id, file)


def test_history_preserves_import_origin_after_file_verification(archive):
    _, _, digital, version_id, tmp_path, _ = archive
    digital.mark_imported_verified(version_id)
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    digital.verify_file(version_id, file)
    assert [entry["origin"] for entry in digital.history(version_id)] == [
        "imported", "application"
    ]
    assert digital.mark_imported_verified(version_id) is False
    assert digital.get_record(version_id)["origin"] == "application"


def test_drive_disconnection_does_not_revoke_verified_status(archive):
    _, _, digital, version_id, tmp_path, db_path = archive
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    saved = digital.verify_file(version_id, file)
    file.unlink()  # Simulate drive going offline, using only a temporary test file.
    reopened = DigitalArchive(db_path)
    assert reopened.get_record(version_id) == saved
    assert len(reopened.list_verified()) == 1


def test_physical_copies_and_preferred_version_remain_intact(archive):
    library, physical, digital, version_id, tmp_path, _ = archive
    physical.set_copies(version_id, "Me", 2)
    file = tmp_path / "example.iso"
    file.write_bytes(b"test file")
    digital.verify_file(version_id, file)
    assert physical.total_copies(version_id) == 2
    assert library.list_games()[0]["preferred_platform"] == "PS2"
    assert len(digital.list_verified()) == 1
