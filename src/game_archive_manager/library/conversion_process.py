"""Run an explicitly trusted converter in a Windows lifetime job.

A trusted stdlib helper waits for a parent signal; the parent attaches the
helper to a kill-on-close job *before* any converter is started. No shell,
and no detached child is accepted as a successful completion. This controls
lifetime, not privilege or the filesystem access of an approved executable.
"""
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic,sleep

_HELPER="import sys,subprocess; sys.exit(subprocess.run(sys.argv[1:],stdin=subprocess.DEVNULL,shell=False).returncode if sys.stdin.buffer.read(1)==b'G' else 125)"


class _Basic(ct.Structure):
    _fields_=[("process_time",ct.c_int64),("job_time",ct.c_int64),("flags",wt.DWORD),
              ("min_ws",ct.c_size_t),("max_ws",ct.c_size_t),("active_limit",wt.DWORD),
              ("affinity",ct.c_size_t),("priority",wt.DWORD),("scheduling",wt.DWORD)]


class _Io(ct.Structure):
    _fields_=[(name,ct.c_uint64) for name in ("read_ops","write_ops","other_ops","read_bytes","write_bytes","other_bytes")]


class _Extended(ct.Structure):
    _fields_=[("basic",_Basic),("io",_Io),("process_memory",ct.c_size_t),("job_memory",ct.c_size_t),
              ("peak_process",ct.c_size_t),("peak_job",ct.c_size_t)]


class _Accounting(ct.Structure):
    _fields_=[(name,ct.c_int64) for name in ("user","kernel","period_user","period_kernel")]+[
        (name,wt.DWORD) for name in ("faults","total","active","terminated")]


class _Job:
    def __init__(self):
        if os.name!="nt":raise OSError("Native Windows converter execution required")
        k=ct.WinDLL("kernel32",use_last_error=True)
        def bind(name,result,*args):
            f=getattr(k,name);f.restype=result;f.argtypes=args;return f
        self.close=bind("CloseHandle",wt.BOOL,wt.HANDLE)
        self.terminate=bind("TerminateJobObject",wt.BOOL,wt.HANDLE,wt.UINT)
        self.open=bind("OpenProcess",wt.HANDLE,wt.DWORD,wt.BOOL,wt.DWORD)
        self.assign=bind("AssignProcessToJobObject",wt.BOOL,wt.HANDLE,wt.HANDLE)
        self.query=bind("QueryInformationJobObject",wt.BOOL,wt.HANDLE,ct.c_int,ct.c_void_p,wt.DWORD,ct.c_void_p)
        create=bind("CreateJobObjectW",wt.HANDLE,ct.c_void_p,wt.LPCWSTR)
        configure=bind("SetInformationJobObject",wt.BOOL,wt.HANDLE,ct.c_int,ct.c_void_p,wt.DWORD)
        self.handle=create(None,None)
        if not self.handle:raise ct.WinError(ct.get_last_error())
        info=_Extended();info.basic.flags=0x2000
        if not configure(self.handle,9,ct.byref(info),ct.sizeof(info)):
            error=ct.WinError(ct.get_last_error());self.close(self.handle);raise error
    def attach(self,pid):
        h=self.open(0x0100|0x0001|0x1000,False,pid)
        if not h:raise ct.WinError(ct.get_last_error())
        try:
            if not self.assign(self.handle,h):raise ct.WinError(ct.get_last_error())
        finally:self.close(h)
    def active(self):
        info=_Accounting()
        if not self.query(self.handle,1,ct.byref(info),ct.sizeof(info),None):raise ct.WinError(ct.get_last_error())
        return info.active
    def finish(self):
        self.close(self.handle)


def run_job(command,workspace,log,*,timeout,max_output,output,cancelled=None):
    """Bound execution, cancel/timeout/error terminates the entire attached job."""
    if cancelled and cancelled():raise ValueError("Conversion cancelled before launch")
    workspace=Path(workspace);log=Path(log);output=Path(output)
    if not Path(command[0]).is_absolute():raise ValueError("Absolute approved executable required")
    job=_Job();process=None
    try:
        # Retain only OS necessities; user PATH, Python configuration and
        # home/config/cache directories are not inherited.
        windir=os.environ.get("SystemRoot",r"C:\Windows")
        env={"SystemRoot":windir,"WINDIR":windir,"PATH":str(Path(windir)/"System32"),
             "TEMP":str(workspace),"TMP":str(workspace),"USERPROFILE":str(workspace),
             "APPDATA":str(workspace),"LOCALAPPDATA":str(workspace)}
        with log.open("xb") as sink:
            process=subprocess.Popen([sys.executable,"-I","-S","-B","-c",_HELPER,*map(str,command)],
                cwd=workspace,env=env,stdin=subprocess.PIPE,stdout=sink,stderr=subprocess.STDOUT,
                shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
            job.attach(process.pid)
            process.stdin.write(b"G");process.stdin.flush();process.stdin.close()
            deadline=monotonic()+timeout
            while process.poll() is None:
                if cancelled and cancelled():raise ValueError("Conversion cancelled")
                if monotonic()>deadline:raise ValueError("Converter exceeded reviewed time limit")
                if log.stat().st_size>16*1024*1024:raise ValueError("Converter exceeded log limit")
                if output.exists() and output.stat().st_size>max_output:raise ValueError("Converter exceeded reviewed output limit")
                sleep(.10)
            if log.stat().st_size>16*1024*1024:raise ValueError("Converter exceeded log limit")
            if output.exists() and output.stat().st_size>max_output:raise ValueError("Converter exceeded reviewed output limit")
            if process.returncode!=0:raise ValueError(f"Converter exited with code {process.returncode}")
            if job.active()!=0:raise ValueError("Converter left running subprocesses")
            if cancelled and cancelled():raise ValueError("Conversion cancelled")
    finally:
        # Closing the only job handle kills descendants even on exception.
        job.finish()
        if process is not None:
            if process.poll() is None:
                try:process.kill()
                except OSError:
                    if process.poll() is None:raise
            process.wait()
            if process.stdin and not process.stdin.closed:process.stdin.close()
