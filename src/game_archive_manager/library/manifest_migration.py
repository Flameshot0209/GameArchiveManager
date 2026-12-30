"""Copy exact directory manifests with native member and folder leases.

Existing matching subsets are only reused on explicit retry. Unrecognized
entries or conflicting bytes are refused; no source or partial is removed.
"""
from contextlib import contextmanager,ExitStack
from pathlib import Path
from .archive_manifest import validate_manifest,_inventory
from .archive_path_evidence import LocatedArchiveEvidence
from .drive_identity import ArchiveLocation
from .existing_archive import verified_file
from .verified_copy import copied_file,exact_file,inspect_folder,_folder_guard
from .pipeline_archive import _check_path,_safe_name


def _member(root,name):
    return Path(root).joinpath(*name.split("/"))


def _shape(root,evidence,*,subset=False):
    dirs,members=validate_manifest(evidence)
    wanted_dirs=set(dirs);wanted_files={r["path"] for r in members}
    found_dirs,found_files=_inventory(root)
    if subset:
        valid=found_dirs<=wanted_dirs and found_files<=wanted_files
    else:
        valid=found_dirs==wanted_dirs and found_files==wanted_files
    if not valid:raise ValueError("Directory contains missing or unrecognized manifest paths")
    return dirs,members,found_dirs,found_files


@contextmanager
def guarded_manifest(root,evidence,*,expected_volume=None,expected_file_id=None,cancelled=None,progress=None,member_locations=None):
    """Verify all exact members under read leases retained until caller commits."""
    with ExitStack() as stack:
        folder,_,_,root_check=stack.enter_context(_folder_guard(root))
        if expected_volume is not None and folder.volume_id!=expected_volume:
            raise ValueError("Manifest volume changed")
        if expected_file_id is not None and folder.file_id!=expected_file_id:
            raise ValueError("Remembered manifest directory identity changed")
        dirs,members,_,_=_shape(root,evidence)
        checks=[root_check]
        for name in dirs:
            child,_,_,check=stack.enter_context(_folder_guard(_member(root,name)))
            if child.volume_id!=folder.volume_id:raise ValueError("Manifest crosses volumes")
            checks.append(check)
        done=0
        for row in members:
            member=exact_file(_member(root,row["path"]),expected_volume=folder.volume_id)
            if member.size_bytes!=row["size"]:raise ValueError("Manifest member size differs")
            digest,check=stack.enter_context(verified_file(member,cancelled=cancelled,allow_empty=True,
                 progress=(lambda n,total,base=done:progress(base+n,evidence["size"])) if progress else None))
            if digest!=row["sha256"]:raise ValueError("Manifest member digest differs")
            if member_locations is not None:member_locations[row["path"]]=member
            checks.append(check);done+=row["size"]
        location=ArchiveLocation(folder.volume_id,folder.path[3:])
        result=LocatedArchiveEvidence(location,folder.path,folder.file_id,evidence["size"],"manifest:"+evidence["sha256"])
        def recheck():
            if cancelled and cancelled():raise ValueError("Manifest verification cancelled")
            for check in checks:check()
            _shape(root,evidence)
        recheck()
        yield result,recheck


@contextmanager
def copied_manifest(source,target_folder,name,evidence,*,confirmed=False,retry=False,
                    expected_source_volume=None,expected_source_id=None,cancelled=None,progress=None,
                    source_members=None,target_members=None):
    if confirmed is not True:raise PermissionError("Explicit directory migration approval required")
    if not _safe_name(name):raise ValueError("Unsafe manifest directory name")
    source=_check_path(source)
    target=Path(target_folder.path)/name
    if source==target or source in target.parents or target in source.parents:
        raise ValueError("Manifest source and destination overlap")
    with _folder_guard(source) as (src,_,_,source_check):
        if expected_source_volume is not None and src.volume_id!=expected_source_volume:
            raise ValueError("Source manifest volume changed")
        if expected_source_id is not None and src.file_id!=expected_source_id:
            raise ValueError("Source manifest identity changed")
        dirs,members,_,_=_shape(source,evidence)
        with _folder_guard(target_folder.path,target_folder) as (_,_,_,parent_check):
            if target.exists() or target.is_symlink():
                if retry is not True:raise FileExistsError("Directory already exists; explicit matching retry required")
            else:target.mkdir()
            with _folder_guard(target) as (target_root,_,_,target_check):
                if target_root.volume_id!=target_folder.volume_id:raise ValueError("Target manifest volume changed")
                _,_,found_dirs,found_files=_shape(target,evidence,subset=True)
                # Preflight each existing member before adding anything.
                for row in members:
                    if row["path"] in found_files:
                        file=exact_file(_member(target,row["path"]),expected_volume=target_root.volume_id)
                        if file.size_bytes!=row["size"]:raise ValueError("Existing target member size differs")
                        with verified_file(file,cancelled=cancelled,allow_empty=True) as (digest,check):
                            if digest!=row["sha256"]:raise ValueError("Existing target member digest differs")
                            check()
                required=sum(row["size"] for row in members if row["path"] not in found_files)
                if inspect_folder(target)[1]<required:
                    raise ValueError("Insufficient free space for remaining manifest members")
                for name in dirs:
                    if cancelled and cancelled():raise ValueError("Directory copy cancelled")
                    if name not in found_dirs:
                        directory=_member(target,name)
                        parent,_=inspect_folder(directory.parent)
                        with _folder_guard(directory.parent,parent):
                            directory.mkdir()
                done=0
                for row in members:
                    source_check();target_check();parent_check()
                    member=exact_file(_member(source,row["path"]),expected_volume=src.volume_id)
                    if member.size_bytes!=row["size"]:raise ValueError("Source member size differs")
                    destination=_member(target,row["path"])
                    folder,_=inspect_folder(destination.parent)
                    if folder.volume_id!=target_root.volume_id:raise ValueError("Target member volume changed")
                    with copied_file(member,folder,destination.name,row["sha256"],confirmed=True,
                                    reuse_matching=retry,allow_empty=True,cancelled=cancelled,
                                    progress=(lambda n,total,base=done:progress(base+n,evidence["size"])) if progress else None):
                        pass
                    done+=row["size"]
                # Reopen all exact files with read leases, then retain both trees
                # through the caller's atomic library registration.
                with guarded_manifest(source,evidence,expected_volume=src.volume_id,
                                      expected_file_id=src.file_id,cancelled=cancelled,member_locations=source_members) as (_,source_verified):
                    with guarded_manifest(target,evidence,expected_volume=target_root.volume_id,
                                          expected_file_id=target_root.file_id,cancelled=cancelled,member_locations=target_members) as (result,target_verified):
                        def recheck():
                            parent_check();source_verified();target_verified()
                        recheck()
                        yield result,recheck
