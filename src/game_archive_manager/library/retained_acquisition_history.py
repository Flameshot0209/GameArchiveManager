"""Read-only evidence for independently completed acquisitions.

A catalog removal must not erase or requeue a completed acquisition ledger row.
Shared packages and unfinished jobs are deliberately outside this policy.
"""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3


def digest(job):
    if (job.state != "complete" or job.stage != "artwork" or job.error is not None
            or type(job.attempts) is not int or job.attempts < 3
            or not re.fullmatch(r"[0-9a-f]{32}", job.job_id)
            or type(job.request) is not dict or "package" in job.request
            or type(job.receipts) is not dict
            or set(job.receipts) != {"download", "extract", "artwork"}):
        raise ValueError("Finish or review queued or artwork-linked work before removing this version")
    extraction = job.receipts["extract"]
    if type(extraction) is not dict or type(extraction.get("registration")) is not dict:
        raise ValueError("Completed acquisition registration evidence is missing")
    registration = extraction["registration"]
    if (set(registration) != {"version_id","size","sha256"}
            or registration["version_id"] != job.version_id
            or type(registration["size"]) is not int or registration["size"] <= 0
            or not isinstance(registration["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", registration["sha256"])):
        raise ValueError("Completed acquisition registration evidence is invalid")
    output = extraction.get("extraction")
    if (type(output) is not dict or type(output.get("evidence")) is not dict
            or output.get("download") != job.receipts["download"]
            or output["evidence"].get("size") != registration["size"]
            or output["evidence"].get("sha256") != registration["sha256"]
            or type(job.receipts["artwork"]) is not dict
            or job.receipts["artwork"].get("status") not in ("assigned","already_assigned")):
        raise ValueError("Completed acquisition receipts disagree")
    stable = [job.job_id,job.version_id,job.stage,job.state,job.request,job.receipts,job.attempts,job.error]
    return sha256(json.dumps(stable,sort_keys=True,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode("ascii")).hexdigest()


def validate_registration(db, job):
    expected = job.receipts["extract"]["registration"]
    row = db.execute("SELECT origin,size_bytes,sha256 FROM digital_records WHERE version_id=?",
                     (job.version_id,)).fetchone()
    if row is None or tuple(row) != ("application",expected["size"],expected["sha256"]):
        raise ValueError("Completed acquisition does not match the retained archive registration")


def valid_history(value):
    return (type(value) is dict and bool(value)
            and all(isinstance(vid,str) and vid.strip() and isinstance(h,str)
                    and re.fullmatch(r"[0-9a-f]{64}",h) for vid,h in value.items()))


def retired_job_ids(library, jobs):
    """Recognize exact deleted identities for display/reconciliation only.

    Never permits an acquisition, restores a record, or changes any queue row.
    Actual restoration additionally authenticates the original backup and ledger.
    """
    by_version = {job.version_id:job for job in jobs if job.state == "complete"}
    if not by_version:
        return set()
    with closing(sqlite3.connect(library.as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        missing = by_version.keys() - {vid for vid, in db.execute("SELECT id FROM game_versions")}
        if not missing:
            return set()
        from .editor_storage import validate_extension
        if not validate_extension(db):
            return set()
        retired = set()
        for subjects, before, after in db.execute(
                "SELECT game_ids_json,before_json,after_json FROM gam_editor_audit WHERE operation='delete_library_records'"):
            old, new = json.loads(before), json.loads(after)
            if type(old) is not dict or "retained_acquisition_history" not in old:
                continue
            history=old["retained_acquisition_history"]
            if (type(new) is not dict or not valid_history(history)
                    or old.get("application_policy") is not True or old.get("archive_policy") is not True
                    or old.keys()!=new.keys() or any(old[k]!=new[k] for k in old.keys()-{"games","game_versions"})
                    or json.loads(subjects)!=[old.get("game_id")]):
                raise ValueError("Malformed retained acquisition history")
            originals, remaining = old.get("game_versions"),new.get("game_versions")
            if (type(originals) is not list or type(remaining) is not list
                    or any(type(row) is not list or len(row)!=5 or row[1]!=old["game_id"]
                           for row in originals+remaining)):
                raise ValueError("Invalid retained acquisition identities")
            removed={row[0] for row in originals}-{row[0] for row in remaining}
            if not history.keys() <= removed:
                raise ValueError("Retained acquisition references unrelated version")
            for vid in history.keys() & missing:
                job=by_version[vid]
                if digest(job)==history[vid]:
                    retired.add(job.job_id)
        return retired
