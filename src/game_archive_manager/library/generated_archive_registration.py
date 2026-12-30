"""Register an extracted, verified native generated member in a sealed library copy.

No production adoption, path input, deletion, or status inference from filenames.
A refused registration leaves existing library snapshots and all source evidence intact.
"""
from hashlib import sha256
import os
from pathlib import Path

from .digital import DigitalArchive
from .generated_library_placement import GeneratedLibraryPlacement, _NAME
from .generated_reviewed_library import publish_reviewed_placement
from .generated_title_storage import GeneratedTitleStorage
from .grid_adapter import LibraryGridAdapter
from .pre_import_backup import PreImportBackup
from .synthetic_finalization import _read_regular
from .native_extraction_source import NativeFixtureExtractionHandoff

_DEV = {"development_mode": True, "confirmed": True}


def register_generated_archive(driver, handoff, prior=None, *, confirmed=False):
    if confirmed is not True or driver._runtime_run is None:
        raise PermissionError("Explicit scoped generated registration required.")
    if type(handoff) is not NativeFixtureExtractionHandoff or handoff._runtime_run is not driver._runtime_run:
        raise ValueError("Exact same-run native extraction handoff required.")
    coordinator = driver._extraction
    if handoff.demand.job_id not in coordinator._settled:
        raise ValueError("Only a settled generated extraction can be registered.")
    inspection = coordinator.inspect(handoff)
    if inspection.status != "validated_complete" or inspection.outcome != "completed":
        raise ValueError("Expected fully verified extracted output.")
    members = handoff._flag.extraction_intent.members
    if len(members) != 1:
        raise ValueError("Single exact generated archive member required.")
    member = members[0]
    source = handoff.evidence
    def current_library():
        if not driver.generated.demo.library_unchanged():
            raise ValueError("Original generated acquisition library changed.")
        if prior is None:
            return driver.generated.demo.library_path
        if type(prior) is not GeneratedLibraryPlacement or prior.run is not driver._runtime_run:
            raise ValueError("Registration copy belongs to another run.")
        return prior.require_library()
    placement = GeneratedLibraryPlacement(driver._runtime_run, resource_gate=driver._resource_gate, **_DEV)
    with placement.admission("import", confirmed=True):
        return _commit_verified_member(placement, source, member, inspection, current_library,
                                       lambda: coordinator.inspect(handoff))


def _commit_verified_member(placement, source, member, inspection, current_library, inspect_again):
    """Internal writer; callers must already hold exact generated recovery or import admission."""
    if inspection.status != "validated_complete" or inspection.outcome != "completed":
        raise ValueError("Verified completed extraction required.")
    if (Path(member.name).name != member.name or inspection.member_count != 1
            or inspection.byte_count != member.byte_count
            or inspection.archive_sha256 != source.archive_sha256):
        raise ValueError("Extracted member differs from the reviewed intent.")
    target = inspection.folder / member.name
    def read_target(expected=None):
        identity, data = _read_regular(target, member.byte_count, expected)
        if len(data) != member.byte_count or sha256(data).hexdigest() != member.sha256:
            raise ValueError("Extracted file differs from its independently expected hash.")
        return identity
    original = current_library()
    file_identity = read_target()
    records = LibraryGridAdapter(original).load()
    versions = [v for g in records if g["id"] == source.game_id
                for v in g["versions"] if v["id"] == source.version_id]
    if len(versions) != 1 or versions[0]["verified"]:
        raise ValueError("Expected an exact pending version in the current generated copy.")
    output, identity = placement.owned.create_file(_NAME)
    GeneratedTitleStorage._copy(original, output)
    placement.owned.checked_file(_NAME, identity)
    digital = DigitalArchive(output)
    digital.initialize()
    record = digital.verify_file(source.version_id, target, expected_sha256=member.sha256)
    if (record["file_path"] != str(target.resolve(strict=True))
            or record["size_bytes"] != member.byte_count or record["hash_matched"] != 1
            or record["sha256"] != member.sha256):
        raise ValueError("Registered file evidence does not match the extraction.")
    read_target(file_identity)
    if current_library() != original or inspect_again() != inspection:
        raise ValueError("Source library or extraction evidence changed during registration.")
    PreImportBackup._validate(output)
    LibraryGridAdapter(output).load()
    with output.open("rb+") as stream:
        os.fsync(stream.fileno())
    placement._file_id = identity
    placement._digest = placement._fingerprint(identity)
    placement._sample_kind = "saved_copy"
    placement.require_library()
    receipt = publish_reviewed_placement(placement)
    return placement, receipt, record
