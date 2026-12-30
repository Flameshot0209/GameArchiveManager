"""Development-only read-only queue dashboard evidence.

The planner's validated historical snapshot is advisory, not proof of live
worker activity, free capacity or permission to dispatch. No writes or probes.
"""
from dataclasses import dataclass

from .dual_engine_planner import SchedulingPlan, plan_dual_engine

KINDS = ("download", "extract")
STATUSES = ("proposed", "awaiting_reservation", "waiting_fifo",
            "waiting_shared_volume", "blocked_reconciliation", "unresolved",
            "terminal")


@dataclass(frozen=True)
class QueueDashboardSnapshot:
    plan: SchedulingPlan

    def rows(self, *, kind="all", status="all"):
        if kind not in ("all", *KINDS) or status not in ("all", *STATUSES):
            raise ValueError("Supported queue dashboard filters required.")
        return tuple(row for row in self.plan.rows
                     if (kind == "all" or row.job.kind == kind)
                     and (status == "all" or row.status == status))

    @property
    def engine_counts(self):
        return tuple((kind, len(self.rows(kind=kind))) for kind in KINDS)

    @property
    def status_counts(self):
        return tuple((status, len(self.rows(status=status))) for status in STATUSES)


def capture_queue_dashboard(journal, *, development_mode=False):
    """Capture an explicitly requested historical view of validated fixture history."""
    if development_mode is not True:
        raise PermissionError("Explicit development-only queue dashboard required.")
    return QueueDashboardSnapshot(plan_dual_engine(journal, development_mode=True))


def claim_status(row):
    """Distinguish a matching recorded claim from a missing or conflicting one."""
    if row.claim is None:
        return "not outstanding"
    if (row.claim.reservation_id == row.job.reservation_id
            and row.claim.demand == row.job.demand):
        return "matching outstanding claim"
    return "conflicting outstanding claim"


def validate_dashboard_update(previous, current):
    """An explicit same-store replacement must not roll back recorded revisions."""
    if (type(previous) is not QueueDashboardSnapshot
            or type(current) is not QueueDashboardSnapshot
            or type(previous.plan) is not SchedulingPlan
            or type(current.plan) is not SchedulingPlan):
        raise ValueError("Exact queue dashboard snapshots required.")
    old, new = previous.plan, current.plan
    if (old.journal_id, old.reservation_store_id) != (new.journal_id, new.reservation_store_id):
        raise ValueError("Dashboard snapshot belongs to another store.")
    if (new.journal_revision < old.journal_revision
            or new.reservation_revision < old.reservation_revision):
        raise ValueError("Dashboard snapshot revisions cannot move backwards.")
    if (new.journal_revision, new.reservation_revision) == (
            old.journal_revision, old.reservation_revision) and new != old:
        raise ValueError("Conflicting dashboard evidence at identical revisions.")
    return current
