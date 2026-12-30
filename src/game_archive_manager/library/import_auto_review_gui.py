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
from .title_identity import title_key

FILTERS = (
    ("All spreadsheet rows", "all"),
    ("Safe new games", NEW_GAME),
    ("Same title and console", EXACT_VERSION),
    ("Other console versions", OTHER_PLATFORM),
    ("Similar titles / editions", SIMILAR_TITLE),
    ("Auto-grouped console versions", "console_group"),
    ("Title recommendations", "title_recommendation"),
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
        self.title_suggestion_rows = set()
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

    def set_title_suggestion_rows(self, source_rows):
        self.title_suggestion_rows = set(source_rows)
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
        if self.category == "title_recommendation":
            return row.source_row in self.title_suggestion_rows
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
        self.similar_auto_approved = set()
        self.title_suggestions = {}
        self.title_actions = {}
        self._blocked_identity_rows = set()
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
        self.similar_auto_approved.clear()
        self.title_suggestions.clear()
        self.title_actions.clear()
        self.proxy.set_title_suggestion_rows(())
        self.panel.model.set_title_suggestions({})
        self._blocked_identity_rows.clear()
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
            if draft.decision_for(n) is None and n not in self._blocked_identity_rows
        )
        self.bulk_button.setEnabled(bool(eligible))
        if self.proxy.report is not None:
            self._update_summary()
        return eligible

    def _approve_clean_similar_during_scan(self, draft, report):
        """Record safe source-only fuzzy titles as distinct games, in memory.

        This is part of Auto Review; it doesn't access or write the database.
        Existing-library matches, duplicates, packages and manual decisions
        remain protected by the independent eligibility validator.
        """
        decisions = {row.source_row: draft.decision_for(row.source_row)
                     for row in draft.plan.rows}
        try:
            eligible = eligible_source_similarity_rows(
                draft.plan, report, decisions, existing_games=draft.existing_games)
            eligible = tuple(n for n in eligible if n not in self._blocked_identity_rows)
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self.panel, "Similar-Title Review Failed", str(exc))
            return ()
        applied = []
        try:
            for number in eligible:
                if draft.decision_for(number) is not None:
                    raise ValueError("Review decisions changed while scanning")
                draft.create_new(number)
                applied.append(number)
                self.panel.session.approve_new(number)
        except (ValueError, TypeError, RuntimeError, PermissionError) as exc:
            for number in applied:
                draft.reset(number)
                self.panel.session.reset(number)
            QMessageBox.warning(self.panel, "Similar-Title Review Cancelled",
                                f"No similar-title decisions from this scan were retained: {exc}")
            return ()
        self.similar_auto_approved.update(applied)
        return tuple(applied)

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
            (f" · Similar source titles auto-approved separately: "
             f"{sum(self.panel.draft.decision_for(n) is not None and self.panel.draft.decision_for(n).action == 'create_game' for n in self.similar_auto_approved)}"
             if self.similar_auto_approved else "") +
            (f" · Multi-game groups: {len(self.package_approval.report.proposals)} "
             f"({sum(len(p.members) for p in self.package_approval.report.proposals)} game links; "
             f"{len(self.package_approval.collection_rows)} container rows mapped, not discarded)"
             if self.package_approval is not None else "") +
            (f" · Matched console-version groups: {len(self.cross_console_groups)} "
             f"({sum(len(g.source_rows) for g in self.cross_console_groups)} source rows; "
             "consolidated only upon confirmed import)"
             if self.cross_console_groups else "")
        )

        if self.title_suggestions:
            self.status.setText(
                self.status.text() + f" · Title suggestions: {len(self.title_suggestions)}")

    def scan(self) -> AutoReviewReport | None:
        draft = self.panel.draft
        if draft is None or self.panel._finalized:
            return None
        try:
            report = classify_import(
                draft.plan,
                existing_versions=existing_versions_from_grid(draft.existing_games),
                existing_aliases=draft.existing_aliases,
            )
        except (ValueError, TypeError, RuntimeError, KeyError) as exc:
            self.package_approval = None
            self._blocked_identity_rows.clear()
            self.title_suggestions.clear()
            self.proxy.set_title_suggestion_rows(())
            self.panel.model.set_title_suggestions({})
            QMessageBox.warning(self.panel, "Auto Review Failed", str(exc))
            self.proxy.set_report(None)
            self.panel.model.set_auto_review_labels({})
            self.refresh_actions()
            return None
        # A library candidate or incomplete search protects every source row
        # sharing that conservative identity, not just the matching sibling.
        # Keep this veto across package, console, similarity and bulk approval;
        # manual choices remain untouched and available for explicit review.
        by_number = {row.source_row: row for row in draft.plan.rows}
        uncertain = set(report.truncated_similarity_rows)
        uncertain.update(item.source_row for item in report.rows
                         if item.candidate_game_ids or item.candidate_version_ids)
        blocked_keys = {title_key(by_number[n].title_or_package, by_number[n].platform)
                        for n in uncertain}
        self._blocked_identity_rows = {
            row.source_row for row in draft.plan.rows
            if title_key(row.title_or_package,row.platform) in blocked_keys
        }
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
            safe_rows = set(report.safe_new_rows) - self._blocked_identity_rows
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
        self.cross_console_groups = tuple(
            group for group in plan_console_identities(
                draft.plan, existing_games=draft.existing_games)
            if not self._blocked_identity_rows.intersection(group.source_rows)
        )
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
        # Safe source-only fuzzy matches are distinct library games, not
        # uncertain matches to records already in the connected library.
        # Use one scan action; no second approval button is necessary.
        self._approve_clean_similar_during_scan(draft, report)
        self.proxy.set_report(report, draft)
        display = {
            NEW_GAME: "Safe New", EXACT_VERSION: "Duplicate / Same Console",
            OTHER_PLATFORM: "Other Console Version",
            SIMILAR_TITLE: "Possible Edition / Title Match",
            SOURCE_REVIEW: "Source Needs Review",
        }
        container_rows = set(self.package_approval.collection_rows) if self.package_approval else set()
        from .import_title_advice import suggest_import_titles
        self.title_suggestions = suggest_import_titles(
            draft.plan, collection_rows=container_rows)
        self.proxy.set_title_suggestion_rows(self.title_suggestions)
        self.panel.model.set_title_suggestions(
            {number: suggestion.proposed_title
             for number, suggestion in self.title_suggestions.items()})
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
                              "Similar Title — Approved as Separate Game" if
                              item.source_row in self.similar_auto_approved and
                              draft.decision_for(item.source_row) is not None and
                              draft.decision_for(item.source_row).action == "create_game" else
                              "Distinct Sequel / Title" if item.category == NEW_GAME
                              and item.explanation.startswith("Distinct sequel")
                              else display[item.category]) +
                             (" · Title Suggested" if item.source_row in self.title_suggestions else "")
            for item in report.rows
        })
        for number in container_rows | member_rows | grouped_rows:
            self.panel.model.announce_changed(number)
        self.panel._refresh_summary()
        self.refresh_actions()
        self.panel._refresh_selection()
        return report

    def approve_all_safe(self, *, automatic: bool = False) -> int:
        """Approve validated safe new rows; require consent only for manual bulk action.

        Automatic approval changes only this in-memory draft. The actual
        database import still requires its separate explicit confirmation.
        """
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
        if not automatic:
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

    def run_on_load(self) -> AutoReviewReport | None:
        """Classify, group, and approve safe new proposals on spreadsheet load.

        All actions remain draft-only. Manual or uncertain rows remain pending.
        When scanning fails, no bulk approval follows that failure.
        """
        report = self.scan()
        if report is not None:
            self.approve_all_safe(automatic=True)
        return report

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

        suggestion = self.title_suggestions.get(number)
        if suggestion is not None:
            self.panel.details.append(
                f"\nTitle suggestion: {suggestion.original_title} -> "
                f"{suggestion.proposed_title}\nReason: {suggestion.reason}\n"
                f"Review state: {self.title_actions.get(number, 'Pending')}. "
                "The original source title is unchanged.")

    def mark_title_action(self, source_row: int, action: str):
        """Reflect a review-only title decision without rescanning identities."""
        if action not in {"renamed", "kept", "later"}:
            raise ValueError("Unknown title-review action")
        self.title_actions[source_row] = action
        suggestion = self.title_suggestions.get(source_row)
        if suggestion is not None:
            visible = {n: s.proposed_title for n, s in self.title_suggestions.items()
                       if self.title_actions.get(n) != "kept"}
            self.proxy.set_title_suggestion_rows(visible)
            self.panel.model.set_title_suggestions(visible)
            labels = dict(self.panel.model._auto_review_labels)
            current = labels.get(source_row, "")
            for postfix in (" · Title Suggested", " · Title Renamed",
                            " · Original Title Kept", " · Review Later"):
                current = current.replace(postfix, "")
            label = {"renamed": "Title Renamed", "kept": "Original Title Kept",
                     "later": "Review Later"}[action]
            labels[source_row] = current + " · " + label
            self.panel.model.set_auto_review_labels(labels)
        self.proxy.invalidate()
        self.refresh_actions()

    def mark_title_actions(self, updates: dict[int, str]):
        """Refresh many already-validated draft choices in one UI operation."""
        if not updates:
            return
        if any(action not in {"renamed", "kept", "later"}
               for action in updates.values()):
            raise ValueError("Unknown title-review action")
        self.title_actions.update(updates)
        visible = {number: suggestion.proposed_title
                   for number, suggestion in self.title_suggestions.items()
                   if self.title_actions.get(number) != "kept"}
        self.proxy.set_title_suggestion_rows(visible)
        self.panel.model.set_title_suggestions(visible)
        labels = dict(self.panel.model._auto_review_labels)
        wording = {"renamed": "Title Renamed", "kept": "Original Title Kept",
                   "later": "Review Later"}
        for number, action in updates.items():
            if number not in self.title_suggestions:
                continue
            current = labels.get(number, "")
            for suffix in (" · Title Suggested", " · Title Renamed",
                           " · Original Title Kept", " · Review Later"):
                current = current.replace(suffix, "")
            labels[number] = current + " · " + wording[action]
        self.panel.model.set_auto_review_labels(labels)
        self.proxy.invalidate()
        self.refresh_actions()

    def freeze(self):
        self.scan_button.setEnabled(False)
        self.bulk_button.setEnabled(False)
