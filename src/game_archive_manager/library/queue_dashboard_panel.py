"""Read-only Qt dashboard of explicitly supplied development queue snapshots.

No workers, journal handles, filesystem paths, capacity probes or automatic
refresh. A caller may supply a newer reviewed snapshot from the same stores.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget, QLabel, QComboBox, QHBoxLayout, QVBoxLayout, QTableWidget,
    QTableWidgetItem, QAbstractItemView, QPlainTextEdit, QCheckBox,
)

from .dual_engine_planner import SchedulingPlan
from .persistent_job_journal import JobRecord
from .queue_dashboard import (
    QueueDashboardSnapshot, KINDS, STATUSES, claim_status,
    validate_dashboard_update,
)


class QueueDashboardPanel(QWidget):
    def __init__(self, snapshot, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only queue dashboard required.")
        if (type(snapshot) is not QueueDashboardSnapshot
                or type(snapshot.plan) is not SchedulingPlan):
            raise ValueError("Exact queue dashboard snapshot required.")
        super().__init__(parent)
        self._snapshot = snapshot
        self._rows = ()
        self._titles = {}
        self._compact = False
        self.setWindowTitle("Queue dashboard — development only")
        layout = QVBoxLayout(self)
        self.warning = warning = QLabel(
            "Recorded historical snapshot — not live worker activity, verified capacity or dispatch authority.")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        self.revisions = QLabel()
        self.summary = QLabel()
        for label in (self.revisions, self.summary):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
        filters = QHBoxLayout()
        self.kind_filter = QComboBox()
        self.status_filter = QComboBox()
        self.kind_filter.addItems(("all", *KINDS))
        self.status_filter.addItems(("all", *STATUSES))
        for label, control in (("Engine", self.kind_filter), ("Advisory status", self.status_filter)):
            filters.addWidget(QLabel(label))
            filters.addWidget(control)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels((
            "FIFO revision", "Job ID", "Engine", "Recorded state",
            "Advisory status", "Claim evidence", "Recorded outcome",
        ))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(False)
        layout.addWidget(self.table)
        self.blockers_label = QLabel("Recorded reconciliation blockers (entire snapshot)")
        layout.addWidget(self.blockers_label)
        self.blockers = QPlainTextEdit()
        self.blockers.setReadOnly(True)
        self.blockers.setMaximumHeight(100)
        layout.addWidget(self.blockers)
        self.details_label = QLabel("Selected job — logical budgets, not actual free space or bytes transferred")
        layout.addWidget(self.details_label)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details)
        self.kind_filter.currentIndexChanged.connect(self._render)
        self.status_filter.currentIndexChanged.connect(self._render)
        self.table.currentCellChanged.connect(self._show_details)
        self._render()

    def enable_compact(self):
        self._compact = True
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderItem(7, QTableWidgetItem("Game"))
        self.table.horizontalHeader().moveSection(self.table.horizontalHeader().visualIndex(7), 0)
        self.table.horizontalHeader().setSectionResizeMode(7, self.table.horizontalHeader().ResizeMode.Stretch)
        self.technical_toggle = QCheckBox("Show technical evidence")
        self.layout().insertWidget(0, self.technical_toggle)
        self.technical_toggle.toggled.connect(self._technical)
        self._technical(False)
        self._render()

    def set_titles(self, titles):
        self._titles = dict(titles)

    def _technical(self, visible):
        for column in (0, 1, 2, 4, 5):
            self.table.setColumnHidden(column, not visible)
        for widget in (self.revisions, self.warning, self.blockers_label, self.blockers,
                       self.details_label, self.details):
            widget.setVisible(visible)

    @property
    def snapshot(self):
        """Last validated displayed snapshot, not a new journal read."""
        return self._snapshot

    def set_snapshot(self, snapshot):
        """Replace displayed evidence explicitly; never fetch or dispatch."""
        self._snapshot = validate_dashboard_update(self._snapshot, snapshot)
        self._render()

    def select_recorded_job(self, job):
        """Navigate only to an exact job in the current validated snapshot."""
        if type(job) is not JobRecord:
            raise ValueError("Exact recorded job required.")
        matches = [row for row in self._snapshot.rows() if row.job == job]
        if len(matches) != 1:
            raise ValueError("Exact recorded job is not present in dashboard snapshot.")
        self.kind_filter.setCurrentText("all")
        self.status_filter.setCurrentText("all")
        for index, row in enumerate(self._rows):
            if row.job == job:
                self.table.setCurrentCell(index, 0)
                self.table.selectRow(index)
                return
        raise ValueError("Recorded job is not visible in dashboard.")

    def _render(self, *_):
        selected = self.table.currentRow()
        selected_job = self._rows[selected].job.demand.job_id if 0 <= selected < len(self._rows) else None
        plan = self._snapshot.plan
        self.revisions.setText(
            f"Journal revision: {plan.journal_revision} | Reservation revision: {plan.reservation_revision}")
        counts = dict(self._snapshot.engine_counts)
        statuses = dict(self._snapshot.status_counts)
        self._rows = self._snapshot.rows(kind=self.kind_filter.currentText(),
                                         status=self.status_filter.currentText())
        self.summary.setText(
            f"Showing {len(self._rows)} of {len(plan.rows)} jobs | "
            f"Downloads: {counts['download']} | Extractions: {counts['extract']} | "
            f"Advisory candidates: {statuses['proposed']} | "
            f"Unresolved: {statuses['unresolved']} | Terminal: {statuses['terminal']}")
        self.blockers.setPlainText("\n".join(plan.blockers) or "No recorded reconciliation blockers.")
        self.table.blockSignals(True)
        try:
            self.table.clearContents()
            self.table.setRowCount(len(self._rows))
            for index, row in enumerate(self._rows):
                job = row.job
                values = (str(row.queue_revision), job.demand.job_id, job.kind, job.state,
                          row.status, claim_status(row), job.outcome or "none")
                if self._compact:
                    values += (self._titles.get(job.demand.job_id, "Unknown generated game"),)
                for column, value in enumerate(values):
                    self.table.setItem(index, column, QTableWidgetItem(value))
            self.table.clearSelection()
            if self._rows:
                selected = next((i for i,r in enumerate(self._rows) if r.job.demand.job_id == selected_job), 0)
                self.table.setCurrentCell(selected, 7 if self._compact else 0)
        finally:
            self.table.blockSignals(False)
        self._show_details()

    def _show_details(self, *_):
        index = self.table.currentRow()
        if not 0 <= index < len(self._rows):
            self.details.setPlainText("No job selected.")
            return
        row = self._rows[index]
        job = row.job
        lines = [
            f"Job: {job.demand.job_id}",
            f"Recorded state: {job.state} (not live worker evidence)",
            f"Advisory status: {row.status}",
            f"FIFO revision: {row.queue_revision}",
            f"Reservation: {job.reservation_id or 'none'}",
            f"Outstanding claim: {row.claim.reservation_id if row.claim is not None else 'none'}",
            f"Claim evidence: {claim_status(row)}",
            f"Attempt: {job.attempt_id or 'none'}",
            f"Recorded outcome: {job.outcome or 'none'}",
        ]
        for role in ("download", "output", "scratch"):
            budget = getattr(job.demand, role)
            amount = "unknown" if budget.bytes_required is None else str(budget.bytes_required)
            lines.append(f"{role}: {amount} bytes | volume {budget.volume_id}")
        if row.claim is not None and claim_status(row) == "conflicting outstanding claim":
            for role in ("download", "output", "scratch"):
                budget = getattr(row.claim.demand, role)
                amount = "unknown" if budget.bytes_required is None else str(budget.bytes_required)
                lines.append(f"Conflicting claim {role}: {amount} bytes | volume {budget.volume_id}")
        self.details.setPlainText("\n".join(lines))
