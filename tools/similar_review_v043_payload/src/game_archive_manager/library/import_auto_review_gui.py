"""Optional Auto Review controls for the existing executable import panel.

This only proposes categories and records *explicit, in-memory* create-game
choices through ImportExecutionDraft. The application still requires separate
confirmation and a verified backup before writing to SQLite.
"""
from __future__ import annotations

from PySide6.QtCore import QSortFilterProxyModel, Qt
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from .auto_review import (NEW_GAME, EXACT_VERSION, OTHER_PLATFORM,
                          SIMILAR_TITLE, SOURCE_REVIEW, AutoReviewReport,
                          classify_import, existing_versions_from_grid)
from .similarity_bulk import eligible_source_similarity_rows

FILTERS = (
    ("All spreadsheet rows", "all"),
    ("Safe new games", NEW_GAME),
    ("Same title and console", EXACT_VERSION),
    ("Other console versions", OTHER_PLATFORM),
    ("Similar titles / editions", SIMILAR_TITLE),
    ("Auto-grouped console versions", "console_group"),
    ("Problematic source rows", SOURCE_REVIEW),
    ("All rows needing attention", "attention"),
    ("Unresolved decisions", "unresolved"),
)


class AutoReviewCategoryProxy(QSortFilterProxyModel):
    """Combine the original free-text search with advisory category filtering."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.report: AutoReviewReport | None = None
        self.draft = None
        self.category = "all"
        self._by_source_row = {}
        self.grouped_rows = set()
        self.setFilterKeyColumn(-1)
        self.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def set_report(self, report: AutoReviewReport | None, draft=None):
        self.report = report
        self.draft = draft
        self._by_source_row = {} if report is None else {
            rec.source_row: rec for rec in report.rows
        }
        self.invalidate()

    def set_grouped_rows(self, source_rows):
        self.grouped_rows = set(source_rows)
        self.invalidate()

    def set_category(self, category: str):
        if category not in {key for _, key in FILTERS}:
            raise ValueError(f"Unknown review filter: {category}")
        self.category = category
        self.invalidate()

    def filterAcceptsRow(self, source_row: int, parent) -> bool:
        if not super().filterAcceptsRow(source_row, parent):
            return False
        if self.category == "all":
            return True
        model = self.sourceModel()
        if model is None or model.session is None:
            return False
        if self.report is None or self.draft is None:
            return False
        row = model.session.plan.rows[source_row]
        rec = self._by_source_row.get(row.source_row)
        if rec is None:
            return False
        if self.category == "console_group":
            return row.source_row in self.grouped_rows
        if self.category == "attention":
            return rec.category != NEW_GAME and self.draft.decision_for(row.source_row) is None
        if self.category == SIMILAR_TITLE:
            return rec.category == SIMILAR_TITLE and row.source_row not in self.grouped_rows
        if self.category == "unresolved":
            return self.draft.decision_for(row.source_row) is None
        return rec.category == self.category


class ImportAutoReviewUI:
    """Install Auto Review controls on a fully constructed executable panel."""

    def __init__(self, panel):
        self.panel = panel
        self.package_approval = None  # Source-backed memberships; committed only on final confirmation.
        self.cross_console_groups = ()
        self.proxy = AutoReviewCategoryProxy(panel)
        panel.model.enable_auto_review_column()
        self.proxy.setSourceModel(panel.model)
        panel.filter = self.proxy
        panel.table.setModel(self.proxy)
        panel.table.setColumnWidth(6, 196)
        # Changing a QTableView model also replaces its selection model.
        panel.table.selectionModel().currentRowChanged.connect(
            lambda *_: panel._refresh_selection())
        panel.table.selectionModel().selectionChanged.connect(
            lambda *_: panel._refresh_selection())
        panel.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.proxy.setFilterFixedString(panel.search.text())

        self.container = QWidget(panel)
        self.container.setObjectName("autoReviewControls")
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(3, 4, 3, 5)
        layout.setSpacing(5)
        commands = QHBoxLayout()
        self.scan_button = QPushButton("Auto Review Spreadsheet", self.container)
        self.scan_button.setObjectName("scanImportAutomatically")
        self.filter_combo = QComboBox(self.container)
        self.filter_combo.setObjectName("filterAutoReviewResults")
        for title, value in FILTERS:
            self.filter_combo.addItem(title, value)
        self.bulk_button = QPushButton("Approve All Safe New Games...", self.container)
        self.bulk_button.setObjectName("approveSafeNewGamesBulk")
        commands.addWidget(self.scan_button)
        commands.addWidget(self.filter_combo, 1)
        commands.addWidget(self.bulk_button)
        layout.addLayout(commands)
        more_actions = QHBoxLayout()
        self.similar_button = QPushButton("Approve Unmatched Similar Titles as Separate Games...", self.container)
        self.similar_button.setObjectName("approveSimilarSourceTitlesBulk")
        self.similar_button.setToolTip("Requires confirmation; creates distinct game records, never merges titles or matches an existing library game.")
        more_actions.addWidget(self.similar_button)
        more_actions.addStretch(1)
        layout.addLayout(more_actions)
        self.status = QLabel("Auto Review has not been run for this spreadsheet.", self.container)
        self.status.setObjectName("autoReviewSummary")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        # The resizable splitter stays the main stretch area.
        index = panel.layout().indexOf(panel.review_splitter)
        if index < 0:
            raise RuntimeError("Expected the secured resizable import review splitter")
        panel.layout().insertWidget(index, self.container)
        self.scan_button.clicked.connect(self.scan)
        self.bulk_button.clicked.connect(self.approve_all_safe)
        self.similar_button.clicked.connect(self.approve_similar_as_separate)
        self.filter_combo.currentIndexChanged.connect(self._filter_changed)
        self.container.setStyleSheet("""
            QWidget#autoReviewControls { background: #1c2b3d; border-radius: 5px; }
            QLabel#autoReviewSummary { color: #afc7de; padding: 2px 5px; }
            QComboBox { color: #edf4ff; background: #2b405b; padding: 6px;
                        border: 1px solid #4c688a; border-radius: 5px; }
        """)
        self.reset_for_new_plan()

    def reset_for_new_plan(self):
        """Discard old recommendations and category filters on any new source."""
        self.package_approval = None
        self.cross_console_groups = ()
        self.proxy.set_report(None)
        self.proxy.set_grouped_rows(())
        self.panel.model.set_auto_review_labels({})
        self.filter_combo.setCurrentIndex(0)
        self.proxy.set_category("all")
        self.status.setText("Auto Review has not been run for this spreadsheet.")
        self.refresh_actions()

    def _filter_changed(self, _index):
        category = self.filter_combo.currentData()
        if category is not None:
            self.proxy.set_category(category)
        self.panel._refresh_selection()

    def refresh_actions(self):
        draft = self.panel.draft
        active = draft is not None and not self.panel._finalized
        self.scan_button.setEnabled(active)
        eligible = () if not active or self.proxy.report is None else tuple(
            n for n in self.proxy.report.safe_new_rows
            if draft.decision_for(n) is None
        )
        self.bulk_button.setEnabled(bool(eligible))
        similar = self._eligible_similar() if active else ()
        self.similar_button.setEnabled(bool(similar))
        if self.proxy.report is not None:
            self._update_summary()
        return eligible

    def _eligible_similar(self):
        draft = self.panel.draft
        report = self.proxy.report
        if draft is None or report is None or self.panel._finalized:
            return ()
        current = {row.source_row: draft.decision_for(row.source_row)
                   for row in draft.plan.rows}
        try:
            return eligible_source_similarity_rows(draft.plan, report, current)
        except (ValueError, TypeError):
            return ()

    def _update_summary(self):
        report = self.proxy.report
        if report is None:
            return
        summary = report.summary()
        remaining = sum(self.panel.draft.decision_for(n) is None
                        for n in report.safe_new_rows) if self.panel.draft else 0
        self.status.setText(
            f"Scanned {summary['total']} rows · "
            f"Safe new: {summary['safe_new']} ({remaining} awaiting approval) · "
            f"Same-console matches: {summary['exact_version']} · "
            f"Other consoles: {summary['other_platform']} · "
            f"Similar titles needing review: "
            f"{sum(item.category == SIMILAR_TITLE and item.source_row not in self.proxy.grouped_rows and self.panel.draft.decision_for(item.source_row) is None for item in report.rows)} · "
            f"Source problems: {summary['source_review']}" +
            (f" · Multi-game groups: {len(self.package_approval.report.proposals)} "
             f"({sum(len(p.members) for p in self.package_approval.report.proposals)} game links; "
             f"{len(self.package_approval.collection_rows)} container rows mapped, not discarded)"
             if self.package_approval is not None else "") +
            (f" · Matched console-version groups: {len(self.cross_console_groups)} "
             f"({sum(len(g.source_rows) for g in self.cross_console_groups)} source rows; "
             "consolidated only upon confirmed import)"
             if self.cross_console_groups else "")
        )

    def scan(self) -> AutoReviewReport | None:
        draft = self.panel.draft
        if draft is None or self.panel._finalized:
            return None
        try:
            report = classify_import(
                draft.plan,
                existing_versions=existing_versions_from_grid(draft.existing_games),
            )
        except (ValueError, TypeError, RuntimeError, KeyError) as exc:
            self.package_approval = None
            QMessageBox.warning(self.panel, "Auto Review Failed", str(exc))
            self.proxy.set_report(None)
            self.panel.model.set_auto_review_labels({})
            self.refresh_actions()
            return None
        # Master Archive package columns may identify multiple game children.
        # Never turn a confirmed multi-game container into a fake one-game row.
        # Scanner decisions remain in memory until the user confirms Import.
        self.package_approval = None
        try:
            from .package_import_coordinator import prepare_package_approval
            approved = prepare_package_approval(draft.plan)
        except (ValueError, TypeError):
            approved = None  # Generic CSV/XLSX imports use the normal workflow.
        if approved is not None and approved.ready:
            # The package scanner has already verified the group membership
            # and console consistency. Explicit C/D container rows are NOT
            # games; the transactional importer creates/links their children.
            # Ordinary rows in repeated column-I groups ARE games. Auto-select
            # clean, previously unresolved members so users do not approve
            # those source rows one by one. Never replace a manual decision or
            # auto-resolve an ambiguous existing game/version.
            member_rows = {
                number for proposal in approved.report.proposals
                if proposal.evidence == "repeated_column_i"
                for number in proposal.source_rows
            }
            safe_rows = set(report.safe_new_rows)
            applied = []
            try:
                for number in approved.collection_rows:
                    if draft.decision_for(number) is None:
                        draft.skip(number)
                        applied.append(number)
                        self.panel.session.skip(number)
                for number in sorted(member_rows & safe_rows):
                    if draft.decision_for(number) is None:
                        draft.create_new(number)
                        applied.append(number)
                        self.panel.session.approve_new(number)
            except (ValueError, RuntimeError, PermissionError) as exc:
                for number in applied:
                    draft.reset(number)
                    self.panel.session.reset(number)
                QMessageBox.warning(self.panel, "Collection Auto Review Failed", str(exc))
                approved = None
            self.package_approval = approved
        # Exact title-equivalent, different-console source rows can represent
        # versions of one logical game, even if fuzzy matching marked them as
        # similar. Every change here is an in-memory Create New proposal. During
        # the confirmed import the shared-transaction coordinator consolidates
        # those version records into one logical game with distinct consoles.
        from .cross_console_identity import plan_console_identities, eligible_group_rows
        self.cross_console_groups = plan_console_identities(
            draft.plan, existing_games=draft.existing_games)
        decisions = {row.source_row: draft.decision_for(row.source_row)
                     for row in draft.plan.rows}
        version_rows = eligible_group_rows(
            self.cross_console_groups, draft.plan, decisions=decisions)
        applied_versions = []
        try:
            for number in version_rows:
                if draft.decision_for(number) is not None:
                    continue
                draft.create_new(number)
                applied_versions.append(number)
                self.panel.session.approve_new(number)
        except (ValueError, RuntimeError, PermissionError) as exc:
            for number in applied_versions:
                draft.reset(number)
                self.panel.session.reset(number)
            self.cross_console_groups = ()
            QMessageBox.warning(self.panel, "Console Version Review Failed", str(exc))
        self.proxy.set_report(report, draft)
        display = {
            NEW_GAME: "Safe New", EXACT_VERSION: "Duplicate / Same Console",
            OTHER_PLATFORM: "Other Console Version",
            SIMILAR_TITLE: "Possible Edition / Title Match",
            SOURCE_REVIEW: "Source Needs Review",
        }
        container_rows = set(self.package_approval.collection_rows) if self.package_approval else set()
        member_rows = ({number for proposal in self.package_approval.report.proposals
                        if proposal.evidence == "repeated_column_i"
                        for number in proposal.source_rows} if self.package_approval else set())
        grouped_rows = {n for g in self.cross_console_groups for n in g.source_rows
                        if draft.decision_for(n) is not None and
                        draft.decision_for(n).action == "create_game"}
        self.proxy.set_grouped_rows(grouped_rows)
        self.panel.model.set_auto_review_labels({
            item.source_row: ("Collection — Automatically Mapped"
                              if item.source_row in container_rows else
                              "Collection Member — Auto Approved"
                              if item.source_row in member_rows and item.category == NEW_GAME
                              and draft.decision_for(item.source_row) is not None
                              and draft.decision_for(item.source_row).action == "create_game" else
                              "Console Variant — Grouped for Import" if
                              item.source_row in grouped_rows else
                              "Distinct Sequel / Title" if item.category == NEW_GAME
                              and item.explanation.startswith("Distinct sequel")
                              else display[item.category])
            for item in report.rows
        })
        for number in container_rows | member_rows | grouped_rows:
            self.panel.model.announce_changed(number)
        self.panel._refresh_summary()
        self.refresh_actions()
        self.panel._refresh_selection()
        return report

    def approve_all_safe(self) -> int:
        """Bulk approve ONLY safe, unresolved create-new entries, after one consent."""
        draft = self.panel.draft
        report = self.proxy.report
        if draft is None or report is None or self.panel._finalized:
            return 0
        if (report.source_sha256 != draft.plan.source_sha256 or
                report.worksheet != draft.plan.worksheet or
                {r.source_row for r in report.rows} !=
                {r.source_row for r in draft.plan.rows}):
            QMessageBox.warning(self.panel, "Outdated Review", "The source plan has changed. Run Auto Review again.")
            return 0
        eligible = self.refresh_actions()
        if not eligible:
            return 0
        answer = QMessageBox.question(
            self.panel, "Approve Safe New Games?",
            f"Approve {len(eligible)} clearly new games in this review session?\n\n"
            "No database records will be written now. Duplicates, other console "
            "versions, and ambiguous entries remain unresolved. A separate final "
            "import confirmation and pre-import backup will still be required.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return 0
        applied = []
        try:
            for number in eligible:
                draft.create_new(number)  # Bridge validates each row again.
                applied.append(number)  # Roll back even if the preview state rejects it.
                self.panel.session.approve_new(number)
        except (ValueError, RuntimeError, PermissionError) as exc:
            # Never leave a half-bulk-approved set after any unexpected failure.
            for number in applied:
                draft.reset(number)
                self.panel.session.reset(number)
            QMessageBox.warning(self.panel, "Bulk Approval Cancelled", f"No bulk decisions were retained: {exc}")
            self.refresh_actions()
            return 0
        if applied:
            last = self.panel.model.rowCount() - 1
            self.panel.model.dataChanged.emit(self.panel.model.index(0, 5),
                                              self.panel.model.index(last, 5))
        self.proxy.invalidate()
        self.panel._refresh_summary()
        self.panel._refresh_selection()
        self.refresh_actions()
        return len(applied)

    def approve_similar_as_separate(self) -> int:
        """Explicitly consent to creating clean, source-only fuzzy titles separately.

        Does not merge records, match library entries, change files, or bypass
        the existing final import confirmation and backup path.
        """
        draft = self.panel.draft
        report = self.proxy.report
        if draft is None or report is None or self.panel._finalized:
            return 0
        candidates = self._eligible_similar()
        if not candidates:
            return 0
        answer = QMessageBox.question(
            self.panel, "Approve Similar Source Titles Separately?",
            f"Create {len(candidates)} separate logical game records for these distinct "
            "incoming spreadsheet titles?\n\n"
            "This does NOT merge sequels, remakes, editions or console releases. "
            "Names may be edited or records explicitly merged in a future library "
            "editor. Exact duplicates, invalid rows, and matches to an existing "
            "library game are excluded.\n\n"
            "Only this review session changes now. A separate final import "
            "confirmation and database backup will still be required.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return 0
        applied=[]
        try:
            # Recalculate after confirmation, to prevent using stale decisions.
            if tuple(candidates) != tuple(self._eligible_similar()):
                raise ValueError("Review changed; rescan before bulk approval")
            for number in candidates:
                draft.create_new(number)
                applied.append(number)
                self.panel.session.approve_new(number)
        except (ValueError, TypeError, RuntimeError, PermissionError) as exc:
            for number in applied:
                draft.reset(number)
                self.panel.session.reset(number)
            QMessageBox.warning(self.panel, "Bulk Approval Cancelled",
                                f"No bulk decisions were retained: {exc}")
            self.refresh_actions()
            return 0
        if applied:
            last = self.panel.model.rowCount() - 1
            if last >= 0:
                self.panel.model.dataChanged.emit(
                    self.panel.model.index(0, 5), self.panel.model.index(last, 5))
        if applied:
            labels = dict(self.panel.model._auto_review_labels)
            labels.update({n: "Similar Title — Approved as Separate Game" for n in applied})
            self.panel.model.set_auto_review_labels(labels)
        self.proxy.invalidate()
        self.panel._refresh_summary()
        self.panel._refresh_selection()
        self.refresh_actions()
        return len(applied)

    def after_decision(self):
        self.proxy.invalidate()
        self.refresh_actions()

    def add_selection_explanation(self):
        report = self.proxy.report
        if report is None:
            return
        number = self.panel._selected_row_number()
        item = self.proxy._by_source_row.get(number)
        if item is not None:
            self.panel.details.append(
                f"\nAuto Review: {item.category.replace('_', ' ').title()}\n"
                f"Reason: {item.explanation}"
            )

    def freeze(self):
        self.scan_button.setEnabled(False)
        self.bulk_button.setEnabled(False)
        self.similar_button.setEnabled(False)
