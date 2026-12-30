"""Explicit per-job output reroute, preserving the verified compressed source."""
from dataclasses import dataclass
from pathlib import Path
import zipfile
from .archive_manifest import plan_members, _clear_owned_partial
from .pipeline_archive import _check_path, _read, _remove
from .application_profiles import configured_destination, _storage_folder
from .destination_anchor import DestinationAnchor


@dataclass(frozen=True)
class AlternatePreview:
    job: object
    location: dict
    target: Path
    old_root: Path
    bytes_required: int
    available: int
    overhead: int


def _old_partial(root,job):
    path=root/job.job_id
    if not path.exists() and not path.is_symlink():
        return None
    _check_path(path)
    if not path.is_dir() or _read(path/".gam-owner.json")!={"job_id":job.job_id,"role":"extract"}:
        raise ValueError("Previous extraction directory is not owned by this job")
    permitted={".gam-owner.json",".gam-payload.part",".gam-files.part"}
    if any(p.name not in permitted for p in path.iterdir()):
        raise ValueError("Previous output contains committed or unfamiliar evidence; review required")
    return path


def _plan(stages,job):
    folder=_check_path(stages.staging/job.job_id)
    if (_read(folder/".gam-owner.json")!={"job_id":job.job_id,"role":"download"}
            or _read(folder/".gam-download.json")!=job.receipts["download"]):
        raise ValueError("Download ownership or receipt changed")
    path=_check_path(folder/"payload.zip",file=True)
    if path.stat().st_size!=job.receipts["download"]["size"]:
        raise ValueError("Downloaded archive size changed")
    try:
        with zipfile.ZipFile(path) as archive:
            return plan_members(archive,stages.max_extracted)
    except (zipfile.BadZipFile,zipfile.LargeZipFile) as exc:
        raise ValueError("Downloaded archive cannot be inspected safely") from exc


def preview(session,job_id,target):
    if session.pipeline.worker_state()!="stopped":
        raise RuntimeError("Stop acquisition before changing destination")
    job=next((j for j in session.pipeline.jobs() if j.job_id==job_id),None)
    if (job is None or job.stage!="extract" or job.state not in ("pending","failed")
            or set(job.receipts)!={"download"}):
        raise ValueError("Select a downloaded, unfinished extraction job")
    session._check_job(job)
    if any(session.digital.get_record(vid) is not None for vid in ([m["version_id"] for m in job.request.get("package",{}).get("members",[])] or [job.version_id])):
        raise ValueError("Registered games cannot be rerouted")
    old=session._output_stages(job).destination
    target=session._validate_alternate_target(Path(target))
    if old==target:
        raise ValueError("Select another output folder")
    _old_partial(old,job)
    if (target/job.job_id).exists() or (target/job.job_id).is_symlink():
        raise ValueError("Alternate destination already contains this job; review required")
    plan=_plan(session.stages,job)
    location=configured_destination(session.layout,target)
    rows=session.stages.capacity.report(session.stages.staging,target)
    output=rows[1]
    if output["error"]:
        raise ValueError(output["error"])
    overhead=max(1024**2,4096*(len(plan.files)+len(plan.directories)))
    if (not rows[0]["error"] and rows[0]["volume"]==output["volume"]
            and session.pipeline.effective_scheduling_mode=="synchronized"):
        overhead+=(plan.total_bytes*3+9)//10
    if output["available"]<plan.total_bytes+overhead:
        raise ValueError("Alternate destination has insufficient capacity for verified extraction")
    return AlternatePreview(job,location,target,old,plan.total_bytes,output["available"],overhead)


def preview_many(session,job_ids,target):
    if type(job_ids) is not tuple or not job_ids or len(set(job_ids))!=len(job_ids):
        raise ValueError("Select exact distinct extraction jobs")
    result=tuple(preview(session,job_id,target) for job_id in job_ids)
    required=sum(row.bytes_required+row.overhead for row in result)
    if required>min(row.available for row in result):
        raise ValueError("Alternate destination has insufficient capacity for the selected queue")
    return result


def confirm(session,reviewed,*,confirmed=False):
    return confirm_many(session,(reviewed,),confirmed=confirmed)


def confirm_many(session,reviewed,*,confirmed=False):
    if confirmed is not True:
        raise PermissionError("Explicit alternate destination approval required")
    if (type(reviewed) is not tuple or not reviewed or any(type(row) is not AlternatePreview for row in reviewed)
            or any(row.target!=reviewed[0].target for row in reviewed)):
        raise ValueError("Exact alternate output previews required")
    fresh=preview_many(session,tuple(row.job.job_id for row in reviewed),reviewed[0].target)
    def identity(row):
        return row.job,row.location,row.old_root,row.bytes_required,row.overhead
    if tuple(map(identity,fresh))!=tuple(map(identity,reviewed)):
        raise ValueError("Alternate extraction evidence changed; review again")
    target=fresh[0].target
    location=fresh[0].location
    if _storage_folder(session.layout,location)!=target:
        raise ValueError("Alternate destination changed during approval")
    cached=session._alternate_stages.get(target)
    if cached is None:
        anchor=DestinationAnchor(target,session.layout.layout_id,create=True)
        try:
            cached=(anchor,session._make_alternate_stages(target))
            session._alternate_stages[target]=cached
        except BaseException:
            anchor.close()
            raise
    binding=cached[0].verify()
    session.pipeline.reroute_extractions(tuple(row.job for row in fresh),
        {"location":location,"binding":binding},confirmed=True)
    warnings=[]
    for row in fresh:
        try:
            path=_old_partial(row.old_root,row.job)
            if path:
                plan=_plan(session.stages,row.job)
                _clear_owned_partial(path/".gam-files.part",plan.directories,[name for name,_ in plan.files])
                _remove(path/".gam-payload.part")
        except (OSError,ValueError) as exc:
            warnings.append(str(exc))
    if warnings:
        return "Alternate destination saved; old partials retained for review: "+"; ".join(warnings)
    return "Alternate destination saved; extraction will restart from zero."
