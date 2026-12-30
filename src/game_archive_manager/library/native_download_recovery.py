"""Generated download and original queue evidence; no live request or resume authority."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import stat
from tempfile import gettempdir

from ..core.runtime_run import (RuntimeFixtureRun, checked_run, recovery_workload_admission,
                                recovery_workload_gate)
from .decision_journal import DecisionJournal, _file_identity, _queue_binding, _queue_event, _queue_reason
from .persistent_drive_registry import _ordinary_path
from .persistent_job_journal import JobJournalStore, PersistentJobJournal
from .persistent_storage_reservations import ReservationStore, PersistentStorageReservations
from .synthetic_finalization import _read_regular, _write_exclusive
from .zip_fixture import MAX_ARCHIVE_BYTES

_DEV = {"development_mode": True}
TICKET_NAME = "native-download-recovery.json"
OUTPUT_NAME = "generated-fixture.zip"
_LIMIT = 16384
_QUEUE_SCOPE = "generated-managed-review-demo"


@dataclass(frozen=True)
class NativeDownloadTicket:
    path: Path
    sha256: str


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _temp_path(path, prefix, name):
    if not isinstance(path, Path):
        raise ValueError("Exact generated path required.")
    if (path.name != name or not path.parent.name.startswith(prefix)
            or not path.is_relative_to(Path(gettempdir()).resolve(strict=True))):
        raise ValueError("Expected original generated temporary fixture path.")
    _ordinary_path(path.parent)
    return path


def _scoped_path(path, prefix, name, runtime_run=None, *, parent=None):
    if runtime_run is None:
        return _temp_path(path, prefix, name)
    if not isinstance(path, Path) or path.name != name:
        raise ValueError("Exact generated runtime path required.")
    checked_run(runtime_run).require_directory(path.parent, prefix, parent=parent)
    return path


def _directory_id(path):
    info = _ordinary_path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError("Expected ordinary generated download directory.")
    return [info.st_dev, info.st_ino]


def _flag(snapshot, flag_id):
    flag = next((item for item in snapshot.flags if item.flag_id == flag_id), None)
    if flag is None or flag.transfer is None or flag.transfer.stream is None or flag.transfer.planned_intent is None:
        raise ValueError("Exact recorded generated stream and plan required.")
    return flag


def _material(journal, flag, directory):
    plan = flag.transfer.planned_intent
    return {
        "version": 1,
        "directory": str(directory),
        "directory_identity": _directory_id(directory),
        "journal": str(journal.path),
        "journal_identity": list(_file_identity(journal.path)),
        "stream": asdict(flag.transfer.stream.identity),
        "plan_sha256": sha256(_canonical(asdict(plan))).hexdigest(),
        "expected_bytes": plan.archive_bytes,
        "expected_sha256": plan.archive_sha256,
    }


def _queue_material(queue, runtime_run=None):
    if type(queue) is not PersistentJobJournal:
        raise ValueError("Exact original generated extraction queue required.")
    store, reservations = queue.store, queue.store.reservation_store
    if (reservations.scope != _QUEUE_SCOPE or queue._reservations.store != reservations):
        raise ValueError("Expected generated managed-review reservation scope.")
    _queue_binding(queue)
    value = {"root": str(reservations.fixture_root), "reservation": {
        "path": str(reservations.path), "id": reservations.store_id,
        "identity": list(reservations.file_identity), "floor": reservations.safety_floor_bytes},
        "journal": {"path": str(store.path), "id": store.journal_id, "identity": list(store.file_identity)}}
    _queue_stores(value, runtime_run)
    return value


def _queue_stores(value, runtime_run=None):
    if type(value) is not dict or set(value) != {"root", "reservation", "journal"}:
        raise ValueError("Unexpected generated queue locator fields.")
    root = _ordinary_path(Path(value["root"]))
    if runtime_run is None:
        if (not root.name.startswith("gam-manual-review-demo-")
                or not root.is_relative_to(Path(gettempdir()).resolve(strict=True))):
            raise ValueError("Expected original generated managed-review root.")
    else:
        checked_run(runtime_run).require_directory(root, "gam-manual-review-demo-")
    reservation, jobs = value["reservation"], value["journal"]
    if (type(reservation) is not dict or set(reservation) != {"path", "id", "identity", "floor"}
            or type(jobs) is not dict or set(jobs) != {"path", "id", "identity"}):
        raise ValueError("Unexpected generated store locator fields.")
    rp = _scoped_path(Path(reservation["path"]), "gam-reservation-fixture-", "reservations.sqlite3",
                      runtime_run, parent=root)
    jp = _scoped_path(Path(jobs["path"]), "gam-job-fixture-", "jobs.sqlite3", runtime_run, parent=root)
    if rp.parent.parent != root or jp.parent.parent != root:
        raise ValueError("Queue and reservation stores are not in the original fixture root.")
    for field in (reservation, jobs):
        if (type(field["identity"]) is not list or len(field["identity"]) != 2
                or any(type(i) is not int or i < 0 for i in field["identity"]) or not field["identity"][1]):
            raise ValueError("Exact generated file identity required.")
    rs = ReservationStore(rp, reservation["id"], _QUEUE_SCOPE, root,
                          tuple(reservation["identity"]), reservation["floor"])
    return rs, JobJournalStore(jp, jobs["id"], tuple(jobs["identity"]), rs)


@contextmanager
def _open_queue(value, runtime_run=None):
    rs, js = _queue_stores(value, runtime_run)
    reservations = PersistentStorageReservations.open(rs, _QUEUE_SCOPE, **_DEV)
    try:
        queue = PersistentJobJournal.open(js, reservations, **_DEV)
        try:
            if _queue_material(queue, runtime_run) != value:
                raise ValueError("Original generated queue locator changed.")
            yield queue
        finally:
            queue.close()
    finally:
        reservations.close()


def seal_native_download(journal, flag, directory, expected_directory, *, queue=None, runtime_run=None, development_mode=False):
    """Seal original exact stream before native acceptance; no file or queue adoption."""
    if development_mode is not True:
        raise PermissionError("Explicit generated-only download evidence required.")
    if type(journal) is not DecisionJournal:
        raise ValueError("Exact generated decision journal required.")
    path = _scoped_path(directory / TICKET_NAME, "gam-native-browser-fixture-", TICKET_NAME, runtime_run)
    _scoped_path(journal.path, "gam-decision-fixture-", "decision_journal.sqlite3", runtime_run)
    if runtime_run is not None and queue is None:
        raise ValueError("Explicit runtime locator requires original generated queue.")
    snapshot = journal.snapshot(**_DEV)
    if (flag != _flag(snapshot, flag.flag_id) or flag.status != "transferring"
            or flag.transfer.stream.last_signal is not None or flag.transfer.received_bytes != 0
            or tuple(_directory_id(directory)) != expected_directory):
        raise ValueError("Original newly bound generated download required.")
    value = _material(journal, flag, directory)
    if queue is not None:
        value.update(version=2, queue=_queue_material(queue, runtime_run))
    if runtime_run is not None:
        value.update(version=3, runtime_scope_sha256=runtime_run.digest())
    data = _canonical(value)
    if len(data) > _LIMIT:
        raise ValueError("Download recovery locator exceeds bounds.")
    _write_exclusive(path, data)
    if (journal.snapshot(**_DEV) != snapshot
            or tuple(_directory_id(directory)) != expected_directory
            or (queue is not None and _queue_material(queue, runtime_run) != value["queue"])
            or (runtime_run is not None and runtime_run.digest() != value["runtime_scope_sha256"])):
        raise ValueError("Generated evidence changed during locator preparation.")
    return NativeDownloadTicket(path, sha256(data).hexdigest())


def _load(ticket, runtime_run=None):
    if type(ticket) is not NativeDownloadTicket:
        raise ValueError("Exact generated download locator required.")
    path = _scoped_path(ticket.path, "gam-native-browser-fixture-", TICKET_NAME, runtime_run)
    identity, data = _read_regular(path, _LIMIT)
    if sha256(data).hexdigest() != ticket.sha256:
        raise ValueError("Download recovery locator digest changed.")
    value = json.loads(data)
    keys = {"version", "directory", "directory_identity", "journal", "journal_identity",
            "stream", "plan_sha256", "expected_bytes", "expected_sha256"}
    versions = (1, 2) if runtime_run is None else (3,)
    if type(value) is not dict or type(value.get("version")) is not int or value["version"] not in versions:
        raise ValueError("Unsupported generated download locator or missing independent runtime receipt.")
    if value["version"] in (2, 3):
        keys.add("queue")
    if value["version"] == 3:
        keys.add("runtime_scope_sha256")
        if value.get("runtime_scope_sha256") != runtime_run.digest():
            raise ValueError("Original independent runtime receipt differs from locator.")
    if (set(value) != keys or data != _canonical(value)
            or value["directory"] != str(path.parent)
            or value["directory_identity"] != _directory_id(path.parent)):
        raise ValueError("Unexpected generated download locator.")
    return identity, data, value


def _inspect_queue(ticket, initial, decision, snapshot, flag, file_result, *, confirm_review=None, runtime_run=None):
    value = initial[2]
    if flag.queue_binding is None:
        if confirm_review is not None:
            raise ValueError("No prepared queue to acknowledge.")
        return {"status": "not_prepared"}
    if value["version"] == 1:
        if confirm_review is not None:
            raise ValueError("Original queue identity not retained.")
        return {"status": "locator_unavailable"}
    try:
        with _open_queue(value["queue"], runtime_run) as queue:
            evidence = queue._evidence()
            observation = decision.inspect_fixture_queue(flag.flag_id, queue, **_DEV)
            if (observation.decision_revision != snapshot.revision
                    or observation.job_revision != len(evidence[0])
                    or queue._evidence() != evidence
                    or decision.inspect_fixture_queue(flag.flag_id, queue, **_DEV) != observation):
                raise ValueError("Generated job or reservation history changed during inspection.")
            job = observation.job
            report = {"status": observation.status,
                    "job_id": flag.extraction_intent.demand.job_id,
                    "job_state": job.state if job is not None else None,
                    "job_outcome": job.outcome if job is not None else None,
                    "queue_revision": observation.job_revision, "reservation_revision": len(evidence[1]),
                    "acknowledgement_review_sha256": None}
            # Only an untouched, existing initial queue event can be acknowledged
            # from this locator. No creation, retry, claim or queue adoption.
            if (observation.status == "committed_awaiting_ack" and not flag.session_open
                    and file_result == "matches_plan" and job is not None and job.state == "queued"):
                jobs, ledger = evidence
                event = _queue_event(jobs, job.demand, _queue_reason(decision.store_id, flag))
                if (event is not None and tuple(e for e in jobs if e.record.demand.job_id == job.demand.job_id) == (event,)
                        and not any(e.reservation.demand.job_id == job.demand.job_id for e in ledger)):
                    report["acknowledgement_review_sha256"] = sha256(_canonical({
                        "purpose": "generated-download-existing-queue-ack-v1", "locator": str(ticket.path),
                        "digest": ticket.sha256, "identity": initial[0], "revision": snapshot.revision,
                        "flag": asdict(flag), "jobs": [asdict(e) for e in jobs], "ledger": [asdict(e) for e in ledger],
                    })).hexdigest()
            if confirm_review is not None:
                digest = report["acknowledgement_review_sha256"]
                if digest is None or confirm_review != digest or _load(ticket, runtime_run) != initial:
                    raise ValueError("Exact eligible acknowledgement review changed; inspect again.")
                identity, data = _read_regular(ticket.path.parent / OUTPUT_NAME, value["expected_bytes"])
                if (len(data) != value["expected_bytes"] or sha256(data).hexdigest() != value["expected_sha256"]
                        or _read_regular(ticket.path.parent / OUTPUT_NAME, value["expected_bytes"], identity)[1] != data):
                    raise ValueError("Generated download bytes changed before acknowledgement.")
                if runtime_run is not None:
                    if _load(ticket, runtime_run) != initial or _queue_material(queue, runtime_run) != value["queue"]:
                        raise ValueError("Generated runtime scope changed before acknowledgement.")
                decision.acknowledge_existing_fixture_queue(flag.flag_id, queue, observation, evidence,
                                                            confirmed=True, **_DEV)
            return report
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, AttributeError, RuntimeError):
        # Keep historical decision and download evidence separate when the actual
        # job store is missing, invalid, moving or inconsistent. No adoption.
        if confirm_review is not None:
            raise
        return {"status": "review_required"}


def _observe_native_download(ticket, *, confirm_review=None, runtime_run=None, development_mode=False):
    """Read current historical journal and, only for recorded completion, bounded bytes.

    A recorded completion or byte match is not a fresh native callback, file
    ownership proof, stopped-write attestation, or permission to enqueue.
    No check of partial output is made for active, failed or cancelled records.
    """
    if development_mode is not True:
        raise PermissionError("Explicit generated-only download inspection required.")
    initial = _load(ticket, runtime_run)
    value = initial[2]
    try:
        journal_path = _scoped_path(Path(value["journal"]), "gam-decision-fixture-", "decision_journal.sqlite3", runtime_run)
        journal = DecisionJournal.reopen(journal_path, value["stream"]["decision_store_id"], **_DEV)
        snapshot = journal.snapshot(**_DEV)
        flag = _flag(snapshot, value["stream"]["flag_id"])
        core = {**value, "version": 1}
        core.pop("queue", None)
        core.pop("runtime_scope_sha256", None)
        if _material(journal, flag, ticket.path.parent) != core:
            raise ValueError("Saved download stream, directory or plan no longer matches.")
        transfer = flag.transfer
        if not 0 < value["expected_bytes"] <= MAX_ARCHIVE_BYTES:
            raise ValueError("Generated download size exceeds bounds.")
        signal = transfer.stream.last_signal
        completed = (flag.status in ("verification_pending", "extraction_intent_ready",
                                     "extraction_queue_prepared", "extraction_queued")
                     and signal is not None and signal.action == "complete")
        file_result = "not_inspected"
        if completed:
            output = ticket.path.parent / OUTPUT_NAME
            try:
                identity, data = _read_regular(output, value["expected_bytes"])
                matches = (len(data) == value["expected_bytes"] and sha256(data).hexdigest() == value["expected_sha256"])
                # No original file-identity or lifetime claim: only repeated bounded
                # content observation with the original recorded plan.
                if _read_regular(output, value["expected_bytes"], identity)[1] != data:
                    raise ValueError("Generated output changed during observation.")
                file_result = "matches_plan" if matches else "differs_or_unavailable"
            except (ValueError, OSError):
                file_result = "differs_or_unavailable"
        queue_report = _inspect_queue(ticket, initial, journal, snapshot, flag, file_result,
                                      confirm_review=confirm_review, runtime_run=runtime_run)
        if confirm_review is not None:
            # Report the new, independently read state, never the old review.
            after = _observe_native_download(ticket, runtime_run=runtime_run, **_DEV)
            expected = {**queue_report, "status": "acknowledged", "acknowledgement_review_sha256": None}
            if (after["status"] != "extraction_queued" or after["revision"] != snapshot.revision + 1
                    or after["queue_observation"] != expected or after["file_observation"] != file_result
                    or after["session_open"]):
                raise ValueError("Queue acknowledgement response uncertain; inspect retained evidence again.")
            return after
        if journal.snapshot(**_DEV) != snapshot or _load(ticket, runtime_run) != initial:
            raise ValueError("Generated download evidence changed; inspect again.")
        return {
            "flag_id": flag.flag_id, "transfer_id": transfer.transfer_id,
            "status": flag.status, "session_open": flag.session_open,
            "revision": snapshot.revision, "last_sequence": transfer.stream.last_sequence,
            "last_action": None if signal is None else signal.action,
            "recorded_bytes": transfer.received_bytes, "expected_bytes": value["expected_bytes"],
            "file_observation": file_result, "directory": value["directory"],
            "queue_observation": queue_report,
        }
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid generated download locator fields.") from exc


def inspect_native_download(ticket, *, runtime_run=None, development_mode=False, resource_gate=None):
    with recovery_workload_admission(runtime_run, resource_gate, development_mode=development_mode):
        return _observe_native_download(ticket, runtime_run=runtime_run, development_mode=development_mode)


def acknowledge_native_download_queue(ticket, review_sha256, *, confirmed=False,
                                      writes_stopped=False, runtime_run=None, development_mode=False, resource_gate=None):
    """Append only an acknowledgement of the exact already-inserted job."""
    if development_mode is not True or confirmed is not True or writes_stopped is not True:
        raise PermissionError("Explicit generated-only queue acknowledgement and stopped-write attestation required.")
    if (type(review_sha256) is not str or len(review_sha256) != 64
            or any(c not in "0123456789abcdef" for c in review_sha256)):
        raise ValueError("Exact reviewed acknowledgement digest required.")
    with recovery_workload_admission(runtime_run, resource_gate, development_mode=development_mode):
        return _observe_native_download(ticket, confirm_review=review_sha256, runtime_run=runtime_run, **_DEV)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--ticket", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--runtime-receipt", help="Independent exact generated runtime run receipt")
    parser.add_argument("--workload-receipt", help="Independent original workload gate receipt for a bound run")
    parser.add_argument("--acknowledge-queue", action="store_true")
    parser.add_argument("--review-sha256")
    parser.add_argument("--writes-stopped", action="store_true")
    args = parser.parse_args(argv)
    try:
        ticket = NativeDownloadTicket(args.ticket, args.sha256)
        runtime_run = (None if args.runtime_receipt is None else
                       RuntimeFixtureRun.reopen(args.runtime_receipt, **_DEV))
        resource_gate = recovery_workload_gate(runtime_run, args.workload_receipt)
        if args.acknowledge_queue:
            result = acknowledge_native_download_queue(ticket, args.review_sha256,
                                                       confirmed=True, writes_stopped=args.writes_stopped,
                                                       runtime_run=runtime_run, resource_gate=resource_gate, **_DEV)
        else:
            if args.review_sha256 is not None or args.writes_stopped:
                raise ValueError("Confirmation flags require an explicit queue acknowledgement.")
            result = inspect_native_download(ticket, runtime_run=runtime_run, resource_gate=resource_gate, **_DEV)
    except (ValueError, PermissionError, OSError, sqlite3.Error, RecursionError, RuntimeError) as exc:
        parser.exit(1, f"Generated download inspection refused: {exc}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
