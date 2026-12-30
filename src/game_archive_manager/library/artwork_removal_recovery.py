"""Repair only exact standalone cancellations proved by a committed removal audit.

The catalog transaction commits first. If power fails before the reserved
artwork ledger commits, startup can replay that one non-destructive transition.
No acquisition job, image or game file is deleted or touched.
"""
from contextlib import closing
import json
import re
import sqlite3

CANCELLATION = "Cancelled: catalog version removed"
STANDALONE_REQUEST = '{"standalone_artwork":true}'


def recover_catalog_artwork_cancellations(library, pipeline):
    if not pipeline.artwork_only:
        raise ValueError("Artwork-only ledger required")
    with pipeline._transaction() as queue:
        pending = {r["version_id"]:r for r in queue.execute(
            "SELECT * FROM pipeline_jobs WHERE stage='artwork' AND state='pending' AND token IS NULL AND request=?",
            (STANDALONE_REQUEST,))}
        if not pending:
            return 0
        with closing(sqlite3.connect(library.as_uri()+"?mode=ro",uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gam_editor_audit'").fetchone():
                return 0
            missing = set(pending)-{vid for vid, in db.execute("SELECT id FROM game_versions")}
            if not missing:
                return 0
            from .editor_storage import validate_extension
            validate_extension(db)
            agreed = set()
            for subjects,old,new in db.execute("SELECT game_ids_json,before_json,after_json FROM gam_editor_audit WHERE operation='delete_library_records'"):
                old,new=json.loads(old),json.loads(new)
                if type(old) is not dict or "cancelled_artwork_jobs" not in old:
                    continue
                jobs=old["cancelled_artwork_jobs"]
                if (type(new) is not dict or old.get("archive_policy") is not True
                        or new.get("archive_policy") is not True or old.get("application_policy") is not True
                        or new.get("application_policy") is not True or type(jobs) is not dict
                        or jobs!=new.get("cancelled_artwork_jobs")
                        or json.loads(subjects)!=[old.get("game_id")]
                        or old.get("game_id")!=new.get("game_id")):
                    raise ValueError("Malformed artwork cancellation audit")
                original,remaining=old.get("game_versions"),new.get("game_versions")
                if (type(original) is not list or type(remaining) is not list
                        or any(type(row) is not list or len(row)!=5 or row[1]!=old["game_id"] for row in original+remaining)):
                    raise ValueError("Invalid artwork cancellation identities")
                removed={r[0] for r in original}-{r[0] for r in remaining}
                for vid,jid in jobs.items():
                    if vid not in removed or not isinstance(jid,str) or not re.fullmatch(r"[0-9a-f]{32}",jid):
                        raise ValueError("Invalid artwork cancellation job identity")
                    if vid in missing and pending[vid]["job_id"]==jid:
                        agreed.add((vid,jid))
        changed=0
        for vid,jid in agreed:
            changed+=queue.execute("UPDATE pipeline_jobs SET state='failed',error=? WHERE version_id=? AND job_id=? AND state='pending' AND token IS NULL AND request=?",
                                   (CANCELLATION,vid,jid,STANDALONE_REQUEST)).rowcount
        return changed
