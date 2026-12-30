"""On-demand read-only observation of the exact selected Windows volume.

Storage provider status is not SMART diagnosis. Unknown/missing telemetry is
reported as unknown; never initiate repair, formatting, dismount or writes.
"""
from dataclasses import dataclass
from pathlib import Path
import ctypes as ct
from ctypes import wintypes as wt
import json
import os
import re
import shutil
import subprocess

from .verified_copy import inspect_folder
from .windows_volume_provider import _Win32VolumeApi


@dataclass(frozen=True)
class DriveHealth:
    path:str
    volume_id:str
    label:str
    filesystem:str
    capacity:int
    free:int
    disk:str
    bus:str
    health:str
    operational:str
    limitation:str


def _volume(folder):
    api=_Win32VolumeApi()
    uri='\\\\?\\Volume{'+folder.volume_id+'}\\'
    label=ct.create_unicode_buffer(261);fs=ct.create_unicode_buffer(261)
    previous=api._get_error_mode()
    if not api._set_error_mode(previous|1,None):raise api._error("Set thread error mode")
    try:
        if not api._info(uri,label,len(label),None,None,None,fs,len(fs)):
            raise api._error("Read selected volume information")
    finally:
        if not api._set_error_mode(previous,None):raise api._error("Restore thread error mode")
    return label.value,fs.value


def _disk(letter):
    if not re.fullmatch("[A-Z]",letter):raise ValueError("Invalid drive letter")
    executable=Path(os.environ["SystemRoot"])/"System32"/"WindowsPowerShell"/"v1.0"/"powershell.exe"
    if not executable.is_file():raise OSError("Windows storage provider unavailable")
    script=("$ErrorActionPreference='Stop';"
            f"$p=@(Get-Partition -DriveLetter '{letter}');"
            "if($p.Count -ne 1){throw 'Ambiguous partition'};"
            "$d=@($p[0] | Get-Disk);if($d.Count -ne 1){throw 'Ambiguous disk'};"
            "$d=$d[0];[pscustomobject]@{disk=[string]$d.Number;bus=[string]$d.BusType;"
            "health=[string]$d.HealthStatus;operational=($d.OperationalStatus -join ', ')}|ConvertTo-Json -Compress")
    result=subprocess.run([str(executable),"-NoProfile","-NonInteractive","-Command",script],
                          capture_output=True,timeout=8,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if result.returncode or len(result.stdout)>4096:
        raise OSError("Windows storage provider did not return an unambiguous disk status")
    row=json.loads(result.stdout.decode("utf-8-sig"))
    if (type(row) is not dict or set(row)!={"disk","bus","health","operational"}
            or any(not isinstance(value,str) or not 0<len(value)<=256 for value in row.values())):
        raise ValueError("Unrecognized Windows storage status")
    return row


def observe(folder,*,confirmed=False,disk_query=None):
    if confirmed is not True:
        raise PermissionError("Authorize read-only inspection of the selected drive")
    evidence,_=inspect_folder(folder)
    # Volume identity is required before and after the storage provider query.
    label,filesystem=_volume(evidence)
    usage=shutil.disk_usage(evidence.path)
    limitation="Windows storage-provider status only; no surface scan or SMART assurance."
    try:
        row=(disk_query or _disk)(evidence.path[0])
        if (type(row) is not dict or set(row)!={"disk","bus","health","operational"}
                or any(not isinstance(v,str) or not v.strip() for v in row.values())):
            raise ValueError("Missing disk health telemetry")
    except (OSError,ValueError,KeyError,subprocess.TimeoutExpired):
        row={key:"Unknown" for key in ("disk","bus","health","operational")}
        limitation="Hardware status unavailable or ambiguous. Capacity and volume identity are observed; health is unknown."
    if inspect_folder(folder)[0]!=evidence:
        raise ValueError("Selected volume or folder changed while reading storage status")
    return DriveHealth(evidence.path,evidence.volume_id,label,filesystem,usage.total,usage.free,
                       row["disk"],row["bus"],row["health"],row["operational"],limitation)
