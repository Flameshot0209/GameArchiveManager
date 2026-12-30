"""Explicit duplicate consolidation and undo in the disposable title editor."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox

from .sandbox_record_dialog import _ReviewDialog
from .sandbox_changes import _read_snapshot
from .duplicate_version_merge import preview_duplicate_merge
from .version_transfer_preview import _norm


class SandboxDuplicateMergeDialog(_ReviewDialog):
    instructions = ("Choose two logical games, one retained version for every overlapping console, "
                    "and an explicit retained preferred version. Matching labels are not proof of equivalence.")
    confirm_title = "Confirm temporary duplicate consolidation"

    def __init__(self, host, path, selected_game=None):
        super().__init__(host, path, "Reconcile Duplicate Console Versions",
                         "TEMPORARY COPY ONLY — confirm genuinely equivalent records. Distinct editions "
                         "and retiring records with dependencies are blocked. Retired IDs remain in "
                         "validated backup and audit evidence. No game files change.")
        self.snapshot = _read_snapshot(path)
        self.source = self.combo("duplicateSourceGame", "Retire logical game:")
        self.survivor = self.combo("duplicateSurvivorGame", "Keep logical game:")
        self.preferred = self.combo("duplicatePreferredVersion", "Preferred retained version:")
        self.choices = {}
        for combo in (self.source, self.survivor):
            combo.addItem("Choose a logical game", None)
            for gid, title in sorted(self.snapshot["games"].items(), key=lambda item: (item[1].casefold(), item[0])):
                combo.addItem(f"{title} [{gid}]", gid)
        self.source.setCurrentIndex(max(0, self.source.findData(selected_game)))
        self.finish_layout("Review Consolidation", "Confirm Consolidation...", "sandboxDuplicate")
        self.source.currentIndexChanged.connect(self._pair_changed)
        self.survivor.currentIndexChanged.connect(self._pair_changed)
        self.preferred.currentIndexChanged.connect(self._invalidate)
        self._pair_changed()

    def _label(self, vid):
        gid, platform, edition, preferred = self.snapshot["versions"][vid]
        return (f"{platform} / {edition or '(unspecified edition)'} — "
                f"{self.snapshot['games'][gid]} [{gid}] — version [{vid}]"
                + (" (originally preferred)" if preferred else ""))

    def _pair_changed(self, *_):
        # Remove old choice widgets when the reviewed subjects change.
        for combo in self.choices.values():
            combo.currentIndexChanged.disconnect(self._choices_changed)
            self.form.removeRow(combo)
        self.choices = {}
        ids = (self.source.currentData(), self.survivor.currentData())
        if all(ids) and ids[0] != ids[1]:
            grouped = {}
            for vid, row in self.snapshot["versions"].items():
                if row[0] in ids:
                    grouped.setdefault(_norm(row[1]), []).append(vid)
            for key, vids in sorted(grouped.items()):
                if len(vids) < 2:
                    continue
                combo = QComboBox()
                combo.setObjectName("duplicateRetainedVersion")
                combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(32)
                combo.addItem("Choose retained version", None)
                for vid in sorted(vids):
                    combo.addItem(self._label(vid), vid)
                self.form.addRow(f"Retain on {key}:", combo)
                self.choices[key] = combo
                combo.currentIndexChanged.connect(self._choices_changed)
        self._choices_changed()

    def _choices_changed(self, *_):
        ids = (self.source.currentData(), self.survivor.currentData())
        with QSignalBlocker(self.preferred):
            self.preferred.clear()
            self.preferred.addItem("Choose retained preferred version", None)
            if all(ids) and ids[0] != ids[1]:
                for vid, row in sorted(self.snapshot["versions"].items()):
                    if row[0] not in ids:
                        continue
                    combo = self.choices.get(_norm(row[1]))
                    if combo is None or combo.currentData() == vid:
                        self.preferred.addItem(self._label(vid), vid)
        self._invalidate()

    def ready(self):
        source, survivor = self.source.currentData(), self.survivor.currentData()
        # Permit read-only review with missing choices, so the user sees
        # blockers and dependency evidence rather than an unexplained refusal.
        return bool(source and survivor and source != survivor)

    def selection(self):
        return (self.source.currentData(), self.survivor.currentData(), self.preferred.currentData(),
                tuple((key, combo.currentData()) for key, combo in sorted(self.choices.items())
                      if combo.currentData() is not None))

    def plan(self):
        source, survivor, preferred, choices = self.selection()
        self.host._check_transfer_target(self.database_path, scoped_operation="merge")
        self.host.change_report()
        plan = preview_duplicate_merge(self.database_path, source, survivor,
                                       preferred_version_id=preferred, retained_choices=choices)
        self.host._check_transfer_target(self.database_path, scoped_operation="merge")
        return plan

    def matches(self, plan):
        return self.ready() and plan.eligible_for_further_review and self.selection() == (
            plan.merge.source.game_id, plan.merge.survivor.game_id,
            plan.merge.preferred_version_id, plan.choices)

    def confirm_text(self, plan):
        return (f"Confirm these are genuinely equivalent logical games and selected duplicate records.\n"
                f"Retire game: {plan.merge.source.title} [{plan.merge.source.game_id}]\n"
                f"Keep game: {plan.merge.survivor.title} [{plan.merge.survivor.game_id}]\n"
                f"Retired version IDs: {', '.join(plan.retired_version_ids)}\n"
                f"Preferred retained version: {plan.merge.preferred_version_id}\n\n"
                "Only this temporary database changes. No files are deleted. "
                "A validated backup and audit are required.")

    def execute(self, plan):
        return self.host._execute_reviewed_duplicate_merge(self.database_path, plan)

    def refresh_host(self, result):
        self.host._refresh_after_merge(result)


class SandboxDuplicateRecoveryDialog(_ReviewDialog):
    instructions = "Choose an unreversed duplicate consolidation from this disposable session."
    confirm_title = "Confirm temporary duplicate consolidation recovery"

    def __init__(self, host, path):
        super().__init__(host, path, "Undo Duplicate Consolidation",
                         "TEMPORARY COPY ONLY — restore original game and retired version IDs, "
                         "owners and preferences from a validated session backup. Later conflicts "
                         "block recovery. No original library write or game-file restoration.")
        self.merge = self.combo("duplicateRecoveryAudit", "Consolidation audit:")
        self.merge.addItem("Choose a consolidation", None)
        for aid, label in host._session_merge_choices(path, duplicate=True):
            self.merge.addItem(label, aid)
        self.finish_layout("Review Recovery", "Confirm Undo Consolidation...", "sandboxDuplicateRecovery")
        self.merge.currentIndexChanged.connect(self._invalidate)
        self._invalidate()

    def ready(self):
        return bool(self.merge.currentData())

    def plan(self):
        return self.host._preview_duplicate_recovery(self.database_path, self.merge.currentData())

    def matches(self, plan):
        return self.merge.currentData() == plan.merge_audit_id

    def confirm_text(self, plan):
        return (f"Reverse consolidation audit: {plan.merge_audit_id}\n"
                f"Restore logical game ID: {plan.retired_game_id}\n"
                f"Restore retired version IDs: {', '.join(plan.restored_version_ids)}\n"
                "Restore original ownership and preferences; keep both audit records and unrelated edits.\n\n"
                "A validated safety backup is required. Only this disposable database changes.")

    def execute(self, plan):
        return self.host._execute_reviewed_duplicate_recovery(self.database_path, plan)

    def refresh_host(self, result):
        self.host._refresh_after_recovery(result)
