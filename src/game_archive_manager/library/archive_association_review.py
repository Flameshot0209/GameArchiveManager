"""In-memory explicit association decisions over matching snapshots.

This service does not open files or databases, establish a trusted database
identity, persist associations, or verify archive content. Caller-supplied
fresh inventory/catalog observations are required to finalize a review plan.
They must be independently revalidated before a future persistent operation.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from .archive_inventory import ArchiveInventory
from .archive_match_catalog import LibraryMatchCatalog
from .archive_matching import (
    ArchiveMatch, ArchiveMatchReport, MatchTarget, _exact, _text, match_archive_inventory,
)
from .archive_path_evidence import LocatedArchiveEvidence


@dataclass(frozen=True)
class ReviewDecision:
    path: str
    action: str
    target: MatchTarget | None
    reason: str


@dataclass(frozen=True)
class ReviewItem:
    match: ArchiveMatch
    decision: ReviewDecision | None


@dataclass(frozen=True)
class ReviewPlan:
    session_id: str
    inventory: ArchiveInventory
    snapshot: LibraryMatchCatalog
    report: ArchiveMatchReport
    decisions: tuple[ReviewDecision, ...]

    @property
    def approvals(self):
        return tuple(d for d in self.decisions if d.action in ("approve", "manual_approve"))


class ArchiveReviewSession:
    """Explicit choices, no default approval, no persistent side effects.

    Automatic approvals require an exact issued suggestion. Manual approvals
    explicitly select a target from the reviewed same-platform catalog,
    preserving the original automatic matching report. Each path
    may have one selected target (version OR package). Different paths with
    the same physical identity may share a target, but conflicting targets or
    inconsistent metadata require a separate reconciliation rather than guessing.
    """

    def __init__(self, inventory: ArchiveInventory, snapshot: LibraryMatchCatalog,
                 *, platform: str):
        if type(snapshot) is not LibraryMatchCatalog:
            raise ValueError("Explicit Master Library catalog snapshot required.")
        self._report = match_archive_inventory(inventory, snapshot.catalog, platform=platform)
        self._inventory = inventory
        self._snapshot = snapshot
        self._session_id = str(uuid4())
        self._matches = {m.archive.observed_path: m for m in self._report.matches}
        key = _exact(platform)
        targets = [MatchTarget('version', v.version_id, v.title, v.platform, v.game_id, v.edition)
                   for v in snapshot.catalog.versions if _exact(v.platform) == key]
        targets.extend(MatchTarget('package', p.package_id, p.title, p.platform,
                                   member_version_ids=p.member_version_ids)
                       for p in snapshot.catalog.packages if _exact(p.platform) == key)
        self._manual_targets = tuple(sorted(targets, key=lambda t: (t.kind, t.target_id)))
        self._decisions = {}
        self._issued = None
        self._closed = False

    @property
    def items(self):
        return tuple(ReviewItem(m, self._decisions.get(path))
                     for path, m in self._matches.items())

    @property
    def manual_targets(self):
        """Existing same-platform catalog targets, separate from filename evidence."""
        return self._manual_targets

    @property
    def pending_count(self):
        return len(self._matches) - len(self._decisions)

    @property
    def closed(self):
        return self._closed

    def _open(self):
        if self._closed:
            raise ValueError("Review session is already closed.")

    def _match(self, path):
        self._open()
        if not isinstance(path, str) or path not in self._matches:
            raise ValueError("Path is not an exact item in this review session.")
        return self._matches[path]

    def _set(self, match, action, target, reason):
        reason = _text(reason, "review reason").strip()
        decision = ReviewDecision(match.archive.observed_path, action, target, reason)
        self._decisions[decision.path] = decision
        self._issued = None
        return decision

    def approve(self, path: str, target: MatchTarget, *, reason: str, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit individual association approval required.")
        match = self._match(path)
        if type(target) is not MatchTarget or not any(
                target is suggestion.target for suggestion in match.suggestions):
            raise ValueError("Select an exact suggestion issued for this review item.")
        return self._set(match, "approve", target, reason)

    def approve_manual(self, path: str, target: MatchTarget, *, reason: str, confirmed=False):
        """Explicit correction or unmatched mapping; never creates a catalog entry.

        Manual selection is a separate audit action, not additional automatic
        name evidence, content verification or authorization to replace a link.
        """
        if confirmed is not True:
            raise PermissionError("Explicit manual association approval required.")
        match = self._match(path)
        if type(target) is not MatchTarget or not any(
                target is choice for choice in self._manual_targets):
            raise ValueError("Select an exact manual target issued by this review session.")
        return self._set(match, "manual_approve", target, reason)

    def skip(self, path: str, *, reason: str):
        return self._set(self._match(path), "skip", None, reason)

    def defer(self, path: str, *, reason: str):
        return self._set(self._match(path), "defer", None, reason)

    def clear(self, path: str):
        self._match(path)
        self._decisions.pop(path, None)
        self._issued = None

    def preview(self) -> ReviewPlan:
        self._open()
        if self.pending_count:
            raise ValueError("Every inventory item requires an explicit decision.")
        by_identity = {}
        # Reject inconsistent size/token for a shared physical file, even if
        # a second path is skipped. Such observations require a fresh scan.
        for path, match in self._matches.items():
            archive = match.archive
            identity = archive.physical_identity_candidate
            metadata = (archive.size_bytes, archive.modified_token)
            previous = by_identity.setdefault(identity, (metadata, None))
            if previous[0] != metadata:
                raise ValueError("Conflicting metadata for a shared physical file.")
            decision = self._decisions[path]
            if decision.action in ("approve", "manual_approve"):
                if previous[1] is not None and previous[1] != decision.target:
                    raise ValueError("Conflicting targets for a shared physical file.")
                by_identity[identity] = (metadata, decision.target)
        self._issued = ReviewPlan(self._session_id, self._inventory, self._snapshot,
                                  self._report, tuple(self._decisions[path] for path in self._matches))
        return self._issued

    def finalize(self, plan: ReviewPlan, *, fresh_inventory: ArchiveInventory,
                 fresh_snapshot: LibraryMatchCatalog, confirmed=False) -> ReviewPlan:
        """Close this session with a confirmed in-memory plan, not saved links.

        Supplied observations must equal the reviewed evidence. Recompute
        suggestions as a separate check. This cannot prove the observations
        were actually obtained recently or lock any external resource.
        """
        self._open()
        if confirmed is not True:
            raise PermissionError("Explicit final review confirmation required.")
        if type(plan) is not ReviewPlan or plan is not self._issued:
            raise ValueError("Review preview is stale or belongs to another session.")
        if (type(fresh_inventory) is not ArchiveInventory
                or type(fresh_snapshot) is not LibraryMatchCatalog
                or fresh_inventory != self._inventory or fresh_snapshot != self._snapshot):
            raise ValueError("Inventory or catalog evidence changed; start a new review.")
        fresh_report = match_archive_inventory(fresh_inventory, fresh_snapshot.catalog,
                                               platform=self._report.platform)
        if fresh_report != self._report:
            raise ValueError("Matching evidence changed; start a new review.")
        self._closed = True
        self._issued = None
        return plan
