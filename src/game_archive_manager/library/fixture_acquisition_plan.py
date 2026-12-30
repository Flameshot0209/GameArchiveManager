"""Advisory storage plan for a reviewed, generated ZIP source fixture.

No download, file paths, native capacity probes, reservations, job dispatch,
cleanup or library writes. Only in-memory generated fixture bytes are accepted.
A plan is not authorization to acquire, write or publish a real game archive.
"""
from dataclasses import dataclass, field

from .archive_matching import _id
from .drive_identity import normalize_volume_id
from .source_adapter import SourceSearchReview, revalidate_fixture_source
from .storage_reservation import ByteBudget, StorageDemand
from .zip_fixture import MAX_ARCHIVE_BYTES, review_zip_fixture


@dataclass(frozen=True)
class GeneratedSourceArtifact:
    source_id: str
    source_revision: int
    candidate_id: str
    payload: bytes = field(repr=False)

    def __post_init__(self):
        _id(self.source_id)
        _id(self.candidate_id)
        if type(self.source_revision) is not int or self.source_revision < 0:
            raise ValueError("Explicit nonnegative source revision required.")
        if type(self.payload) is not bytes or not 0 < len(self.payload) <= MAX_ARCHIVE_BYTES:
            raise ValueError("Bounded immutable generated ZIP bytes required.")


@dataclass(frozen=True)
class FixtureStorageRoute:
    staging_volume_id: str
    destination_volume_id: str
    download_job_id: str
    extraction_job_id: str

    def __post_init__(self):
        for role in ("staging_volume_id", "destination_volume_id"):
            object.__setattr__(self, role, normalize_volume_id(getattr(self, role)))
        for job in (self.download_job_id, self.extraction_job_id):
            _id(job)
            if any(ord(c) < 32 for c in job):
                raise ValueError("Job IDs must not contain control characters.")
        if self.download_job_id == self.extraction_job_id:
            raise ValueError("Download and extraction require different job IDs.")


@dataclass(frozen=True)
class PlannedMember:
    name: str
    byte_count: int
    sha256: str


@dataclass(frozen=True)
class FixtureAcquisitionPlan:
    review: SourceSearchReview
    route: FixtureStorageRoute
    archive_sha256: str
    archive_bytes: int
    members: tuple[PlannedMember, ...]
    download: StorageDemand
    extraction: StorageDemand

    @property
    def expanded_bytes(self):
        return sum(member.byte_count for member in self.members)

    @property
    def combined_budgets(self):
        """Conservative simultaneous outstanding claims, not measured capacity."""
        totals = {}
        for demand in (self.download, self.extraction):
            for volume, count in demand.totals:
                totals[volume] = totals.get(volume, 0) + count
        return tuple(sorted(totals.items()))


def _member_extension(name):
    stem, separator, suffix = name.rpartition(".")
    if not stem or not separator or not suffix:
        raise ValueError("Generated member has no explicit file extension.")
    return "." + suffix.lower()


def plan_fixture_acquisition(reviewed, snapshot, catalog, artifact, route,
                             *, development_mode=False):
    """Recheck the exact advisory selection, ZIP contents and byte budgets.

    The existing synthetic pipeline writes a partial archive and a separately
    verified published archive, then stages and publishes the expanded files.
    Reserve both copies for each phase; extraction's input is already present.
    No storage is actually reserved by this function.
    """
    if development_mode is not True:
        raise PermissionError("Explicit development-only acquisition planning required.")
    if type(artifact) is not GeneratedSourceArtifact or type(route) is not FixtureStorageRoute:
        raise ValueError("Exact generated source artifact and logical storage route required.")
    fresh = revalidate_fixture_source(reviewed, snapshot, catalog, development_mode=True)
    candidate = fresh.selection.recommended
    if fresh.selection.status != "unique_candidate" or candidate is None:
        raise ValueError("A unique reviewed source candidate is required.")
    if (artifact.source_id != candidate.source_id
            or artifact.candidate_id != candidate.candidate_id
            or artifact.source_revision != fresh.result.source_revision):
        raise ValueError("Generated artifact does not match the selected source revision and candidate.")
    if candidate.archive_format != ".zip":
        raise ValueError("Only generated ZIP artifacts are supported by this planner.")
    archive = review_zip_fixture(artifact.payload, development_mode=True)
    actual_formats = tuple(sorted(_member_extension(m.name) for m in archive.members))
    if actual_formats != tuple(sorted(candidate.output_formats)):
        raise ValueError("Actual member formats differ from the reviewed source metadata.")
    if any(m.byte_count == 0 for m in archive.members):
        raise ValueError("Empty generated game members require review.")
    packed, expanded = archive.archive_bytes, archive.expanded_bytes
    staging, destination = route.staging_volume_id, route.destination_volume_id
    download = StorageDemand(route.download_job_id, ByteBudget(staging, packed),
                             ByteBudget(staging, packed), ByteBudget(staging, 0))
    extraction = StorageDemand(route.extraction_job_id, ByteBudget(staging, 0),
                               ByteBudget(destination, expanded), ByteBudget(destination, expanded))
    members = tuple(PlannedMember(m.name, m.byte_count, m.sha256) for m in archive.members)
    return FixtureAcquisitionPlan(fresh, route, archive.archive_sha256, packed,
                                  members, download, extraction)


def revalidate_fixture_acquisition(plan, snapshot, catalog, artifact, route,
                                   *, development_mode=False):
    """Refuse any changed advisory plan; never return a dispatch capability."""
    if development_mode is not True:
        raise PermissionError("Explicit development-only acquisition planning required.")
    if type(plan) is not FixtureAcquisitionPlan:
        raise ValueError("Exact fixture acquisition plan required.")
    fresh = plan_fixture_acquisition(plan.review, snapshot, catalog, artifact, route,
                                     development_mode=True)
    if fresh != plan:
        raise ValueError("Fixture acquisition evidence changed; review again.")
    return fresh
