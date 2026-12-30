"""Unified read-only session history and explicit recovery dispatch.

Only audited, supported operations in the current disposable session can be
reviewed for reversal. The existing operation-specific backends remain the
authority for backup validation, dependency checks and transactional writes.
"""
from __future__ import annotations

from dataclasses import dataclass
import json

from .sandbox_changes import _read_snapshot, summarize_sandbox_changes


# Stable audit operation names, not display labels or inferred title matches.
_POLICIES = {
    "merge_logical_games": ("Logical-game merge", "recover_logical_game_merge", "merge_audit_id"),
    "merge_duplicate_versions": ("Duplicate consolidation", "recover_duplicate_version_merge", "merge_audit_id"),
    "merge_distinct_editions": ("Distinct-edition merge", "recover_distinct_edition_merge", "merge_audit_id"),
    "delete_library_records": ("Record removal", "restore_library_records", "deletion_audit_id"),
}


@dataclass(frozen=True)
class SessionRecoveryEntry:
    audit_id: str
    operation: str
    label: str
    subjects: tuple[str, ...]
    recorded_at: str
    state: str
    reversal_audit_id: str | None = None
    later_audit_id: str | None = None

    @property
    def reviewable(self):
        return self.state == "review_available"

    def as_text(self):
        states = {
            "review_available": "Review available — backup and current-state checks still required",
            "reversed": "Reversed in this session",
            "later_history": "Blocked by later identity history",
            "unsupported": "No supported selective reversal",
            "reversal": "Recorded reversal (history only)",
        }
        lines = [self.label, f"Operation: {self.operation}",
                 f"Audit ID: {self.audit_id}", f"Recorded at: {self.recorded_at}",
                 "Game IDs: " + ", ".join(self.subjects), states[self.state]]
        if self.reversal_audit_id:
            lines.append(f"Linked reversal audit: {self.reversal_audit_id}")
        if self.later_audit_id:
            lines.append(f"Later affected audit: {self.later_audit_id}")
        return "\n".join(lines)


@dataclass(frozen=True)
class SessionRecoveryReview:
    entry: SessionRecoveryEntry
    plan: object

    def as_text(self):
        return self.entry.as_text() + "\n\n" + self.plan.as_text()


def session_recovery_history(baseline_path, working_path, *, application_owned=False):
    """Return new session audits only, after normal sandbox reconciliation.

    A review-available entry is not an eligibility or backup integrity claim.
    Later changes outside the audit history are checked by each recovery backend.
    """
    if not application_owned:
        summarize_sandbox_changes(baseline_path, working_path)
    before = _read_snapshot(baseline_path)
    after = _read_snapshot(working_path)
    if application_owned and any(after["audits"].get(aid) != row for aid, row in before["audits"].items()):
        raise ValueError("Original application editor audit evidence changed")
    current = {aid: row for aid, row in after["audits"].items() if aid not in before["audits"]}
    ordered = sorted(current.items(), key=lambda item: (item[1][-1], item[0]))
    parsed = []
    inverse_policies = {inverse: (original, link) for original, (_, inverse, link) in _POLICIES.items()}
    reversals = {}
    for aid, (operation, raw_subjects, old_json, _, when) in ordered:
        subjects = json.loads(raw_subjects)
        if not isinstance(subjects, list) or not subjects or any(
                not isinstance(x, str) or not x.strip() for x in subjects):
            raise ValueError("Invalid session audit subjects.")
        if operation in inverse_policies:
            original, link = inverse_policies[operation]
            linked = json.loads(old_json)[link]
            if linked in reversals or linked not in current or current[linked][0] != original:
                raise ValueError("Invalid session recovery linkage.")
            reversals[linked] = aid
        parsed.append((aid, operation, tuple(subjects), old_json, when))
    entries = []
    for index, (aid, operation, subjects, old_json, when) in enumerate(parsed):
        label = operation.replace("_", " ").capitalize()
        if operation in _POLICIES:
            label = _POLICIES[operation][0]
            old = json.loads(old_json)
            titles = dict(old["games"])
            label += " — " + " / ".join(f"{titles[gid]} [{gid}]" for gid in subjects)
            if operation == "delete_library_records" and old["version_id"] is not None:
                vid = old["version_id"]
                version = next(r for r in old["game_versions"] if r[0] == vid)
                label += f" — {version[2]} / {version[3] or '(unspecified edition)'} [{vid}]"
            later = next((later_id for later_id, _, later_subjects, _, _ in parsed[index+1:]
                          if set(subjects) & set(later_subjects)), None)
            state = "reversed" if aid in reversals else "later_history" if later else "review_available"
            entries.append(SessionRecoveryEntry(aid, operation, label, subjects, when, state,
                                                reversals.get(aid), later if state == "later_history" else None))
        else:
            entries.append(SessionRecoveryEntry(aid, operation, label, subjects, when,
                "reversal" if operation in inverse_policies else "unsupported"))
    return tuple(reversed(entries))
