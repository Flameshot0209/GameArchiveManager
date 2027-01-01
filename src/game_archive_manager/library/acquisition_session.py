"""Application-owned acquisition coordinator, independent of any active tab.

The caller supplies an explicit permitted catalog and destination. No
production source is activated by default; the queue survives a closed
application and can resume under the same profile and destination.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import re
import sqlite3

from ..core.application_layout import ApplicationLayout
from .application_artwork_cache import ApplicationArtworkCache
from .authorized_transport import AuthorizedHTTPS, require_archive_source
from .digital import DigitalArchive
from .grid_adapter import LibraryGridAdapter
from .pending_download_review import read_application_pending
from .persistent_pipeline import PersistentPipeline
from .pipeline_archive import (
    ArchiveStages, DigitalRegistration, _check_path, _read, reconcile_relocated_registration,
)
from .destination_anchor import DestinationAnchor
from .pipeline_artwork import ArtworkStage
from .local_artwork_cache import _versions


@dataclass(frozen=True)
class AuthorizedRelease:
    version_id: str
    title: str
    platform: str
    edition: str
    url: str
    expected_zip_sha256: str
    artwork_region: str = ""
    expected_extracted_bytes: int | None = None
    expected_download_bytes: int | None = None
    source_search_override: str = ""
    package_id: str = ""
    package_name: str = ""
    package_members: tuple = ()

    def __post_init__(self):
        if self.expected_download_bytes is not None and (
                type(self.expected_download_bytes) is not int or not 0 < self.expected_download_bytes <= 2**50):
            raise ValueError("Invalid expected download size")
        if self.expected_extracted_bytes is not None and (
                type(self.expected_extracted_bytes) is not int or not 0 < self.expected_extracted_bytes <= 2**50):
            raise ValueError("Invalid expected extracted size")
        if (not all(isinstance(x, str) and x.strip()
                    for x in (self.title, self.platform, self.url))
                or not isinstance(self.version_id, str)
                or (self.version_id and not self.version_id.strip())
                or not isinstance(self.edition, str)
                or not isinstance(self.artwork_region, str)
                or not isinstance(self.source_search_override, str)
                or not isinstance(self.expected_zip_sha256, str)
                or (self.expected_zip_sha256
                    and not re.fullmatch("[0-9a-fA-F]{64}", self.expected_zip_sha256))):
            raise ValueError("Invalid explicitly permitted release manifest entry")
        from .package_acquisition import normalize_package
        object.__setattr__(self,"package_members",normalize_package(self))


class AcquisitionSession:
    def __init__(self, *, layout, destination, releases, access_rules,
                 artwork_resolver, may_use_artwork, max_download_bytes, max_extracted_bytes,
                 transport=None, staging=None, auto_artwork=False):
        if (type(layout) is not ApplicationLayout
                or ApplicationLayout._open(layout.root, layout.mode, create=False) != layout):
            raise ValueError("Select an existing application-owned layout")
        self.layout = layout
        self.profile_issue = ""
        self.profile_restart_required = False
        from threading import Lock
        self.archive_review_lock = Lock()
        self._artwork_lock = Lock()
        self.artwork_identity_lock = Lock()
        self.auto_artwork = auto_artwork is True
        self.shutdown_requested = False
        self.artwork_enabled = bool(artwork_resolver.providers)
        self.destination = None if destination is None else _check_path(destination)
        if self.destination is not None:
            if not self.destination.is_dir():
                raise ValueError("Select an existing authorized extraction destination")
            # App-managed data is not a game destination.
            if self.destination == layout.root or layout.root in self.destination.parents:
                raise ValueError("Select a game destination outside application-owned state")

        self.external_staging = None if staging is None else _check_path(staging)
        if self.external_staging is not None:
            if self.destination is None:
                raise ValueError("External staging requires an authorized extraction destination")
            paths = (layout.root, self.destination)
            if (not self.external_staging.is_dir() or any(self.external_staging == p
                    or self.external_staging in p.parents or p in self.external_staging.parents for p in paths)):
                raise ValueError("Select a separate staging folder outside application state and archive destination")

        entries = tuple(releases)
        if any(type(entry) is not AuthorizedRelease for entry in entries):
            raise ValueError("Use explicit release manifest entries")
        if entries and self.destination is None:
            raise ValueError("A permitted release catalog requires an explicit destination")
        self.releases = {entry.version_id: entry for entry in entries if entry.version_id}
        catalog = [entry for entry in entries if not entry.version_id]
        self.catalog = {(entry.title, entry.platform, entry.edition): entry for entry in catalog}
        if (len(self.releases) + len(catalog) != len(entries)
                or len(self.catalog) != len(catalog)):
            raise ValueError("Duplicate release manifest entries")
        self.package_releases = tuple(entry for entry in entries if entry.package_members)
        from .package_acquisition import validate_release_groups
        validate_release_groups(entries)
        self.rules = tuple(access_rules)
        for entry in entries:
            require_archive_source(entry.url, self.rules)
        self.transport = transport or AuthorizedHTTPS(self.rules)
        self.max_download = max_download_bytes
        if any(entry.expected_extracted_bytes is not None and entry.expected_extracted_bytes > max_extracted_bytes
               for entry in entries):
            raise ValueError("Expected extracted size exceeds authorized output limit")
        if any(entry.expected_download_bytes is not None and entry.expected_download_bytes > max_download_bytes
               for entry in entries):
            raise ValueError("Expected download size exceeds authorized download limit")
        self.adapter = LibraryGridAdapter(layout.library_database())
        self.digital = DigitalArchive(layout.library_database())
        self.cache = ApplicationArtworkCache.open_layout(layout, create=True)
        self.artwork = ArtworkStage(resolver=artwork_resolver, cache=self.cache,
                                    read_games=self.adapter.load, may_use=may_use_artwork,
                                    read_version_game=lambda vid:self.adapter.load(version_id=vid),
                                    identity_guard=lambda: self.artwork_identity_lock)
        self.stages = None if self.destination is None else ArchiveStages(
            staging_root=self.external_staging or layout.directory("staging"), destination_root=self.destination,
            open_source=self._open_source, register=self._register,
            resume_source=self._open_range if callable(getattr(self.transport, "open_range", None)) else None,
            max_download_bytes=max_download_bytes, max_extracted_bytes=max_extracted_bytes)
        self.pipeline = PersistentPipeline(layout.queue_database())
        try:
            self.artwork_pipeline = PersistentPipeline(
                layout.directory("queues") / "artwork.sqlite3", artwork_only=True)
        except BaseException:
            self.pipeline.close()
            self.cache.close()
            raise
        if self.stages is not None:
            self.stages.progress = self.pipeline.report_progress
        self.destination_anchor = None
        self.destination_binding = None
        self.staging_anchor = None
        self.staging_binding = None
        self.relocation_issues = []
        self._alternate_stages = {}
        try:
            from .artwork_removal_recovery import recover_catalog_artwork_cancellations
            recover_catalog_artwork_cancellations(layout.library_database(), self.artwork_pipeline)
            if self.destination is None:
                return
            self.destination_anchor = DestinationAnchor(self.destination, layout.layout_id, create=True)
            self.destination_binding = self.destination_anchor.verify()
            if self.external_staging is not None:
                self.staging_anchor = DestinationAnchor(self.external_staging, layout.layout_id, create=True, role="staging")
                self.staging_binding = self.staging_anchor.verify()
            verified = {record["version_id"]: record for record in self.digital.list_verified()}
            jobs = self.pipeline.jobs()
            from .retained_acquisition_history import retired_job_ids
            try:
                retired = retired_job_ids(layout.library_database(),jobs)
            except (OSError, ValueError, sqlite3.Error) as exc:
                retired = set()
                self.relocation_issues.append(("catalog-history",str(exc)))
            for job in jobs:
                if job.job_id in retired:
                    continue
                if job.request.get("destination") != self.destination_binding or "extract" not in job.receipts:
                    continue
                try:
                    from .archive_migration import canonical_migration_registered
                    if canonical_migration_registered(self.digital, job):
                        continue
                    current = verified.get(job.version_id)
                    if not current or current["origin"] != "application":
                        raise ValueError("Historical registration no longer matches the acquisition")
                    target = self._output_stages(job).destination
                    if "package" in job.request:
                        # Shared members can have nested output paths.
                        if any(not (target/job.job_id) in Path(verified[m["version_id"]]["file_path"]).parents
                               for m in job.request["package"]["members"]):
                            from .package_acquisition import reconcile_package
                            reconcile_package(self.digital,job,target)
                    elif Path(current["file_path"]).parent.parent != target:
                        reconcile_relocated_registration(self.digital, job, target)
                except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                    self.relocation_issues.append((job.job_id, str(exc)))
        except BaseException:
            self.artwork_pipeline.close()
            self.pipeline.close()
            if self.destination_anchor is not None:
                self.destination_anchor.close()
            if self.staging_anchor is not None:
                self.staging_anchor.close()
            for anchor, _ in self._alternate_stages.values():
                anchor.close()
            self.cache.close()
            raise

    def pending(self, platform):
        return read_application_pending(self.layout, platform=platform)

    def _request(self, release):
        request = {"title": release.title, "platform": release.platform, "edition": release.edition,
                "url": release.url, "artwork_region": release.artwork_region,
                "expected_zip_sha256": release.expected_zip_sha256.lower() or None,
                "destination": self.destination_binding}
        if self.staging_binding is not None:
            request["staging"] = self.staging_binding
        if release.expected_extracted_bytes is not None:
            request["expected_extracted_bytes"] = release.expected_extracted_bytes
        if release.expected_download_bytes is not None:
            request["expected_download_bytes"] = release.expected_download_bytes
        if release.package_members:
            from .package_acquisition import package_request
            request["package"] = package_request(release)
        return request

    @staticmethod
    def _identity(version):
        return version.title, version.platform, version.edition

    def _validated_release(self, version, versions, identity_counts=None):
        identity = self._identity(version)
        release = self.releases.get(version.version_id)
        if release is not None:
            return release if (release.title, release.platform, release.edition) == identity else None
        entry = self.catalog.get(identity)
        if entry is None:
            return None
        # Exact catalog matching is useful before spreadsheet-created IDs
        # exist. Duplicate library identities are never matched implicitly.
        count = (sum(self._identity(other) == identity for other in versions.values())
                 if identity_counts is None else identity_counts[identity])
        if count != 1:
            return None
        return replace(entry, version_id=version.version_id)

    def prepare(self, platform):
        """Read current preferred pending versions; no downloads or writes."""
        pending = self.pending(platform)
        # The validated pending catalog already includes every version in this
        # same read transaction. Avoid a second full grid read and quadratic
        # ambiguity scans when preparing catalog-matched releases.
        from collections import Counter
        versions = {version.version_id: version for version in pending.library.catalog.versions}
        identity_counts = Counter(self._identity(version) for version in versions.values())
        from .package_acquisition import matches_snapshot
        packages = {entry.version_id:entry for entry in self.package_releases
                    if entry.platform==platform and matches_snapshot(entry,pending,require_pending=True)}
        result=[]
        for row in pending.rows:
            vid=row.version.version_id
            if vid in packages:
                result.append((row,packages[vid]))
            elif row.status=="pending":
                release=self._validated_release(row.version,versions,identity_counts)
                result.append((row,release if release is None or not release.package_members else None))
        return tuple(result)

    def archive_review_operation(self):
        from contextlib import contextmanager
        @contextmanager
        def operation():
            if not self.archive_review_lock.acquire(blocking=False):
                raise RuntimeError("Another archive operation is active")
            try:
                if self.pipeline.worker_state()!="stopped" or getattr(self.pipeline,"_inflight",0):
                    raise ValueError("Stop acquisition before verifying existing archives")
                yield
            finally:
                self.archive_review_lock.release()
        return operation()

    def queue_console(self, platform):
        with self.archive_review_operation():
            return self._queue_console(platform)

    def _queue_console(self, platform):
        """Enqueue only exact eligible versions covered by this permitted catalog."""
        if self.profile_restart_required:
            raise ValueError("Restart to apply the newly saved source profile")
        queued, unresolved = [], []
        existing = {job.version_id:job for job in self.pipeline.jobs()}
        occupied={m["version_id"]:job.version_id for job in existing.values()
                  for m in job.request.get("package",{}).get("members",[])}
        occupied.update({vid:vid for vid in existing})
        for row, release in self.prepare(platform):
            if release is None:
                unresolved.append(row.version.version_id)
            else:
                request = self._request(release)
                members = [m.version_id for m in release.package_members] or [release.version_id]
                if any(vid in occupied and occupied[vid]!=release.version_id for vid in members):
                    raise ValueError("A package member already belongs to a different job")
                if release.package_members and any(j.request.get("url")==release.url and j.version_id!=release.version_id
                                                  for j in existing.values()):
                    raise ValueError("Package source already belongs to another job")
                prior = existing.get(release.version_id)
                if prior is not None and "alternate_output" in prior.request:
                    if {k:v for k,v in prior.request.items() if k!="alternate_output"} != request:
                        raise ValueError("Existing rerouted job source identity changed")
                    queued.append(prior)
                else:
                    queued.append(self.pipeline.enqueue(release.version_id, request))
        return tuple(queued), tuple(unresolved)

    def _check_job(self, job):
        versions = _versions(self.adapter.load())
        version = versions.get(job.version_id)
        release = self._validated_release(version, versions) if version is not None else None
        if release is None or {k:v for k,v in job.request.items() if k!="alternate_output"} != self._request(release):
            raise ValueError("Library identity, source profile or destination changed")
        if release.package_members:
            from .package_acquisition import matches_snapshot
            if not matches_snapshot(release,self.pending(release.platform)):
                raise ValueError("Package member eligibility or identity changed")
        if self.destination_anchor is None or self.destination_anchor.verify() != self.destination_binding:
            raise ValueError("Authorized destination identity changed")
        if self.staging_anchor is not None and self.staging_anchor.verify() != self.staging_binding:
            raise ValueError("Authorized staging identity changed")
        return release

    def _check_download_eligibility(self,job,release):
        pending=self.pending(release.platform)
        if release.package_members:
            from .package_acquisition import matches_snapshot
            if not matches_snapshot(release,pending,require_pending=True):
                raise ValueError("Package is no longer eligible for acquisition")
        elif job.version_id not in pending.pending_version_ids:
            raise ValueError("Version is no longer eligible for acquisition")

    def _open_source(self, job):
        release = self._check_job(job)
        self._check_download_eligibility(job,release)
        return self.transport.open(release.url, max_bytes=self.max_download)

    def _open_range(self, job, *, offset, total, etag):
        release = self._check_job(job)
        self._check_download_eligibility(job,release)
        return self.transport.open_range(release.url, max_bytes=self.max_download,
                                         offset=offset, total=total, etag=etag)

    def _register(self, job, path, evidence):
        release = self._check_job(job)
        if Path(path).parent.parent != self._output_stages(job).destination:
            raise ValueError("Registration does not match approved output destination")
        if release.package_members:
            from .package_acquisition import register_package,reconcile_package
            existing=[self.digital.get_record(m.version_id) for m in release.package_members]
            if any(row and not Path(path).parent in Path(row["file_path"]).parents for row in existing if row and row["file_path"]):
                prior=_read(path.parent/".gam-register.json")
                recovered=replace(job,receipts={**job.receipts,"extract":prior})
                return reconcile_package(self.digital,recovered,self._output_stages(job).destination)
            return register_package(self.digital,job,path,evidence)
        pending = self.pending(release.platform).pending_version_ids
        if job.version_id not in pending and self.digital.get_record(job.version_id) is None:
            raise ValueError("Version is no longer eligible for archive registration")
        current = self.digital.get_record(job.version_id)
        if (current and current["origin"] == "application"
                and Path(current["file_path"]) != path):
            # An interruption may have committed registration and its receipt,
            # but not yet advanced the SQLite queue. The independent receipt
            # is sufficient to reconcile an explicitly moved destination.
            prior = _read(path.parent / ".gam-register.json")
            recovered = replace(job, receipts={**job.receipts, "extract": prior})
            if prior["extraction"]["download"] != job.receipts["download"]:
                raise ValueError("Relocated extraction belongs to another download")
            reconcile_relocated_registration(self.digital, recovered, self._output_stages(job).destination)
        return DigitalRegistration(self.digital)(job, path, evidence)

    def _download(self, job):
        self._check_job(job)
        return self.stages.download(job)

    def _extract(self, job):
        self._check_job(job)
        return self._output_stages(job).extract(job)

    def _output_stages(self, job):
        from .application_profiles import _storage_folder
        alternate = job.request.get("alternate_output")
        if alternate is None:
            return self.stages
        if type(alternate) is not dict or set(alternate)!={"location","binding"}:
            raise ValueError("Invalid alternate extraction route")
        target = _storage_folder(self.layout,alternate["location"])
        self._validate_alternate_target(target)
        cached = self._alternate_stages.get(target)
        if cached is None:
            anchor = DestinationAnchor(target,self.layout.layout_id,create=False)
            try:
                if anchor.verify()!=alternate["binding"]:
                    raise ValueError("Alternate destination identity changed")
                cached = (anchor,self._make_alternate_stages(target))
                self._alternate_stages[target]=cached
            except BaseException:
                anchor.close()
                raise
        anchor, stages = cached
        if anchor.verify()!=alternate["binding"]:
            raise ValueError("Alternate destination identity changed")
        stages.synchronized_shared = (self.pipeline.effective_scheduling_mode=="synchronized"
            and stages.capacity.shared_volume(stages.staging,stages.destination))
        return stages

    def _validate_alternate_target(self,target):
        target = _check_path(target)
        if not target.is_dir() or any(target==p or target in p.parents or p in target.parents
                      for p in (self.layout.root,self.stages.staging,self.destination)):
            raise ValueError("Select an independent folder outside existing application and archive roots")
        return target

    def _make_alternate_stages(self,target):
        return ArchiveStages(staging_root=self.stages.staging,destination_root=target,
            open_source=self._open_source,register=self._register,
            max_download_bytes=self.stages.max_download,max_extracted_bytes=self.stages.max_extracted,
            progress=self.pipeline.report_progress,capacity=self.stages.capacity)

    def preview_alternate(self,job_id,target):
        from .alternate_output import preview
        return preview(self,job_id,target)

    def preview_alternate_queue(self,job_ids,target):
        from .alternate_output import preview_many
        return preview_many(self,job_ids,target)

    def confirm_alternate_queue(self,reviewed,*,confirmed=False):
        from .alternate_output import confirm_many
        return confirm_many(self,reviewed,confirmed=confirmed)

    def confirm_alternate(self,reviewed,*,confirmed=False):
        from .alternate_output import confirm
        return confirm(self,reviewed,confirmed=confirmed)

    def queue_artwork(self, version_ids, *, retry_failed=False, retry_revision=False):
        if self.shutdown_requested:
            raise ValueError("GAM is closing; pending artwork remains queued")
        if not self.artwork_enabled or self.profile_restart_required:
            raise ValueError("No active permitted online artwork provider is configured")
        ids = tuple(dict.fromkeys(version_ids))
        # Same identity lock as title edits and final artwork assignment. No
        # stale version can be enqueued after a concurrent removal commits.
        with self.artwork_identity_lock:
            if len(ids) <= 8:
                known = {vid for vid in ids if vid in _versions(self.adapter.load(version_id=vid))}
            else:
                known = _versions(self.adapter.load())
            if any(vid not in known for vid in ids):
                raise ValueError("Artwork request contains a missing library version")
            # Acquisition owns artwork retrieval for its exact queued members.
            acquiring = set()
            for job in self.pipeline.jobs():
                if job.state in ("pending", "running"):
                    acquiring.add(job.version_id)
                    acquiring.update(m["version_id"] for m in
                                     (job.request.get("package") or {}).get("members", ()))
            eligible = tuple(vid for vid in ids if vid not in acquiring)
            # Automatic retries are revision-scoped, unlike explicit retries.
            # Never retry a cancelled version or a job already running.
            from . import artwork_retry_policy as policy
            from .artwork_removal_recovery import CANCELLATION
            due = False
            self.artwork_retry_issue = ""
            if (retry_revision and not retry_failed
                    and self.artwork_pipeline.worker_state() == "stopped"):
                try:
                    due = policy.needs_retry(self.layout)
                except (OSError, ValueError) as exc:
                    self.artwork_retry_issue = f"Artwork update retry unavailable: {exc}"
            changed = self.artwork_pipeline.enqueue_artwork(eligible, retry_failed=retry_failed)
            if due:
                eligible_set = set(eligible)
                failed = [job.version_id for job in self.artwork_pipeline.jobs()
                          if job.version_id in eligible_set and job.state == "failed"
                          and job.error != CANCELLATION]
                changed += self.artwork_pipeline.enqueue_artwork(failed, retry_failed=True)
                try:
                    policy.mark_retried(self.layout)
                except (OSError, ValueError) as exc:
                    self.artwork_retry_issue = f"Artwork update retry record unavailable: {exc}"
            if (self.artwork_pipeline.worker_state() == "stopped"
                    and any(job.state == "pending" for job in self.artwork_pipeline.jobs())):
                self.artwork_pipeline.start({"artwork": self._standalone_artwork})
            return changed

    def _standalone_artwork(self, job):
        if job.request != {"standalone_artwork": True}:
            raise ValueError("Invalid standalone artwork request")
        with self._artwork_lock:
            return self.artwork(job)

    def _retrieve_artwork(self, job):
        with self._artwork_lock:
            return self._retrieve_acquisition_artwork(job)

    def _retrieve_acquisition_artwork(self, job):
        release=self._check_job(job)
        if release.package_members:
            results={}
            failures=[]
            for member in release.package_members:
                try:
                    results[member.version_id]=self.artwork(replace(job,version_id=member.version_id))
                except Exception as exc:
                    failures.append(f"{member.title}: {exc}")
            if failures:
                raise ValueError("Package artwork needs review: "+"; ".join(failures))
            return {"status":"package assigned","members":results}
        return self.artwork(job)

    def shared_storage(self):
        if self.stages is None:
            raise ValueError("No authorized destination/source profile is configured")
        return self.stages.capacity.shared_volume(self.stages.staging, self.stages.destination)

    def start(self):
        with self.archive_review_operation():
            return self._start_workers()

    def _start_workers(self):
        if self.shutdown_requested:
            raise ValueError("GAM is closing; pending acquisitions remain queued")
        if self.profile_restart_required:
            raise ValueError("Restart to apply the newly saved source profile")
        if self.stages is None:
            raise ValueError("No authorized destination/source profile is configured")
        shared = self.shared_storage()
        self.stages.synchronized_shared = self.pipeline.resolve_scheduling(shared) == "synchronized" and shared
        self.pipeline.start({"download": self._download, "extract": self._extract,
                             "artwork": self._retrieve_artwork})

    def stop_after_current(self):
        self.pipeline.stop_after_current()

    def close(self):
        self.artwork_pipeline.request_stop()
        self.pipeline.close()
        self.artwork_pipeline.close()
        if self.destination_anchor is not None:
            self.destination_anchor.close()
        if self.staging_anchor is not None:
            self.staging_anchor.close()
        for anchor, _ in self._alternate_stages.values():
            anchor.close()
        self.cache.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
