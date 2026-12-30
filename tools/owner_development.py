"""Owner-only developer utility (not included in Standard/Portable runtimes).

Drafts contain committed source only. Tests run in a disposable Windows
Sandbox VM without networking, clipboard, or production resource mappings.
The VM feature and verified offline test dependencies must already be available.
Make Live can prepare a local signed candidate, never install or publish it.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
import zipfile

from game_archive_manager.core.portable_bootstrap import canonical,check_path,verify_payload
from game_archive_manager.library.archive_manifest import _safe_relative

_ALLOWED=("src","tests","tools","scripts/windows","pyproject.toml","requirements-dev.txt")
_NAME=re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHA=re.compile(r"[0-9a-f]{64}")
_COMMIT=re.compile(r"[0-9a-f]{40}")
_MAX_BYTES=512*1024*1024
_MAX_FILES=20000


def _ordinary(path,file=False):
    return check_path(path,file=file)


def _new(path):
    path=Path(path)
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise ValueError("Choose a new absolute path")
    _ordinary(path.parent)
    return path


def _separate(a,b):
    if a==b or a in b.parents or b in a.parents:
        raise ValueError("Owner workspace must be separate from other resource trees")


def _json(path):
    path=_ordinary(path,True)
    if path.stat().st_size>65536:raise ValueError("Invalid owner metadata size")
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path,doc):
    with path.open("xb") as handle:
        handle.write(canonical(doc));handle.flush();os.fsync(handle.fileno())


def _password(password,salt):
    if not isinstance(password,str) or not 12<=len(password)<=256:
        raise ValueError("Choose a personal password of 12 to 256 characters")
    return hashlib.scrypt(password.encode("utf-8"),salt=salt,n=32768,r=8,p=1,dklen=32,maxmem=64*1024*1024)


def initialize(root,password):
    root=_new(root)
    salt=secrets.token_bytes(32)
    secret=_password(password,salt)
    root.mkdir()
    for name in ("drafts","runs"):(root/name).mkdir()
    _write(root/"owner.json",dict(format=1,salt=salt.hex(),digest=secret.hex()))
    return root


def authenticate(root,password):
    root=_ordinary(root)
    marker=_json(root/"owner.json")
    if (type(marker) is not dict or set(marker)!={"format","salt","digest"} or marker["format"]!=1
            or not all(isinstance(marker[k],str) and _SHA.fullmatch(marker[k]) for k in ("salt","digest"))):
        raise ValueError("Invalid owner credential record")
    if not hmac.compare_digest(_password(password,bytes.fromhex(marker["salt"])),bytes.fromhex(marker["digest"])):
        raise PermissionError("Owner password incorrect")
    for name in ("drafts","runs"):_ordinary(root/name)
    return root


def _name(name):
    if not isinstance(name,str) or not _NAME.fullmatch(name):raise ValueError("Use a safe draft/run name")
    return name


def _digest_tree(root):
    root=_ordinary(root)
    inventory=[];total=0
    for parent,dirs,files in os.walk(root,followlinks=False,onerror=lambda e:(_ for _ in ()).throw(e)):
        for name in sorted(dirs):
            path=_ordinary(Path(parent)/name)
            relative=path.relative_to(root).as_posix()
            if not _safe_relative(relative):raise ValueError("Unsafe draft directory")
            inventory.append((relative,None))
        for name in sorted(files):
            path=_ordinary(Path(parent)/name,True)
            relative=path.relative_to(root).as_posix()
            if not _safe_relative(relative):raise ValueError("Unsafe draft file")
            size=path.stat().st_size;total+=size
            if total>_MAX_BYTES:raise ValueError("Draft exceeds size bound")
            h=hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda:stream.read(1024*1024),b""):h.update(block)
            inventory.append((relative,h.hexdigest()))
        if len(inventory)>_MAX_FILES:raise ValueError("Draft exceeds file count")
    if len({row[0].casefold() for row in inventory})!=len(inventory):
        raise ValueError("Case-conflicting draft paths")
    return hashlib.sha256(canonical(sorted(inventory))).hexdigest()


def create_draft(root,password,repo,commit,name):
    root=authenticate(root,password);repo=_ordinary(repo);_separate(root,repo)
    name=_name(name)
    if not isinstance(commit,str) or not _COMMIT.fullmatch(commit):
        raise ValueError("Use an exact verified commit ID")
    target=_new(root/"drafts"/name)
    actual=subprocess.check_output(["git","-C",str(repo),"rev-parse","--verify",commit+"^{commit}"],text=True).strip()
    if actual!=commit:raise ValueError("Requested commit differs")
    data=subprocess.check_output(["git","-C",str(repo),"archive","--format=zip",commit,"--",*_ALLOWED])
    if len(data)>_MAX_BYTES:raise ValueError("Source archive exceeds size bound")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries=archive.infolist()
        seen=set()
        if len(entries)>_MAX_FILES or sum(e.file_size for e in entries)>_MAX_BYTES:
            raise ValueError("Source archive exceeds bounds")
        for entry in entries:
            path=entry.filename.rstrip("/")
            mode=entry.external_attr>>16
            if (not _safe_relative(path) or path.casefold() in seen or
                    stat.S_IFMT(mode) not in (0,stat.S_IFDIR,stat.S_IFREG) or
                    not any(path==a or path.startswith(a+"/") for a in _ALLOWED)
                    and not any(a.startswith(path+"/") for a in _ALLOWED)):
                raise ValueError("Unsafe or unexpected Git archive member")
            seen.add(path.casefold())
        target.mkdir();source=target/"source";source.mkdir()
        for entry in entries:
            path=source.joinpath(*entry.filename.rstrip("/").split("/"))
            if entry.is_dir():path.mkdir(parents=True,exist_ok=True)
            else:
                path.parent.mkdir(parents=True,exist_ok=True)
                with archive.open(entry) as inp,path.open("xb") as out:shutil.copyfileobj(inp,out)
    _write(target/"draft.json",dict(format=1,commit=commit,initial_sha256=_digest_tree(source)))
    return source


def _draft(root,name):
    path=_ordinary(root/"drafts"/_name(name))
    doc=_json(path/"draft.json")
    if (set(doc)!={"format","commit","initial_sha256"} or doc["format"]!=1
            or not _COMMIT.fullmatch(doc["commit"]) or not _SHA.fullmatch(doc["initial_sha256"])):
        raise ValueError("Invalid draft identity")
    return _ordinary(path/"source"),doc


def _mapped(parent,host,guest,read_only):
    node=ET.SubElement(parent,"MappedFolder")
    for key,value in (("HostFolder",str(host)),("SandboxFolder",guest),("ReadOnly",str(read_only).lower())):
        ET.SubElement(node,key).text=value


# Guest runner is outside editable project code. Only a dedicated output folder
# is writable on the host. No host Python/venv is executed or installed.
_GUEST=r"""
$ErrorActionPreference = 'Stop'
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$base = 'C:\GAMTest'
New-Item -ItemType Directory -Path $base | Out-Null
Copy-Item -LiteralPath 'C:\GAMInput\source' -Destination $base -Recurse
Copy-Item -LiteralPath 'C:\GAMRuntime' -Destination "$base\app" -Recurse
Copy-Item -LiteralPath 'C:\GAMInput\portable-manifest.json' -Destination $base
Set-Location "$base\source"
& "$base\app\python\python.exe" -I -S -B 'C:\GAMInput\run_tests.py' *> 'C:\GAMResults\pytest.log'
$code = $LASTEXITCODE
[System.IO.File]::WriteAllText('C:\GAMResults\exit-code.txt', [string]$code)
Write-Host "Isolated GAM test exit: $code. Review pytest.log before closing Windows Sandbox."
"""
_RUNNER=r"""
import sys,runpy
from pathlib import Path
root=Path(r'C:\GAMTest\source')
verify=runpy.run_path(r'C:\GAMInput\verify_runtime.py')['verify_payload']
verify(root.parent,Path(r'C:\GAMInput\runtime-sha.txt').read_text().strip())
sys.path[:0]=[str(root/'src'),str(root/'tests'),str(root),r'C:\GAMTest\app\site',r'C:\GAMInput\deps']
import pytest
raise SystemExit(pytest.main(['-q','--junitxml=C:/GAMResults/results.xml']))
"""


def prepare_test(root,password,name,run_name,runtime,manifest_sha,dependencies):
    root=authenticate(root,password);source,doc=_draft(root,name)
    runtime=_ordinary(runtime);dependencies=_ordinary(dependencies)
    _separate(root,runtime);_separate(root,dependencies);_separate(runtime,dependencies)
    if not isinstance(manifest_sha,str) or not _SHA.fullmatch(manifest_sha):
        raise ValueError("Exact qualified runtime hash required")
    verify_payload(runtime,manifest_sha)
    _ordinary(runtime/"app"/"python"/"python.exe",True)
    _ordinary(dependencies/"pytest"/"__init__.py",True)
    if {p.name for p in (runtime/"app").iterdir()}!={"site","python"}:
        raise ValueError("Runtime app contains unexpected components")
    # Copy only the offline pytest dependency packages, never a complete
    # development environment, editable .pth files, or user data.
    names={"pytest","_pytest","pluggy","packaging","iniconfig","pygments","colorama"}
    required={"pytest","_pytest","pluggy","packaging","iniconfig","pygments"}
    selected=[p for p in dependencies.iterdir() if p.name in names or
              any(re.fullmatch(re.escape(n)+r"-[0-9][A-Za-z0-9_.-]*\.dist-info",p.name) for n in names)]
    if not required<={p.name for p in selected}:
        raise ValueError("Offline pytest dependency packages are missing")
    target=_new(root/"runs"/_name(run_name))
    digest=_digest_tree(source)
    target.mkdir();inp=target/"input";inp.mkdir();out=target/"results";out.mkdir()
    shutil.copytree(source,inp/"source",symlinks=True)
    if _digest_tree(inp/"source")!=digest or _digest_tree(source)!=digest:
        raise ValueError("Draft changed during test snapshot; do not use incomplete run")
    deps=inp/"deps";deps.mkdir()
    for package in selected:
        before=_digest_tree(package)
        shutil.copytree(package,deps/package.name,symlinks=True)
        if _digest_tree(deps/package.name)!=before or _digest_tree(package)!=before:
            raise ValueError("Offline dependency changed during snapshot")
    from game_archive_manager.core import portable_bootstrap
    shutil.copyfile(_ordinary(Path(portable_bootstrap.__file__),True),inp/"verify_runtime.py")
    (inp/"runtime-sha.txt").write_text(manifest_sha,encoding="ascii")
    shutil.copyfile(_ordinary(runtime/"portable-manifest.json",True),inp/"portable-manifest.json")
    (inp/"run.ps1").write_text(_GUEST,encoding="utf-8")
    (inp/"run_tests.py").write_text(_RUNNER,encoding="utf-8")
    configuration=ET.Element("Configuration")
    for tag,value in (("Networking","Disable"),("ClipboardRedirection","Disable"),("PrinterRedirection","Disable"),
                      ("AudioInput","Disable"),("VideoInput","Disable"),("vGPU","Disable"),("ProtectedClient","Enable")):
        ET.SubElement(configuration,tag).text=value
    mapped=ET.SubElement(configuration,"MappedFolders")
    _mapped(mapped,inp,r"C:\GAMInput",True)
    _mapped(mapped,runtime/"app",r"C:\GAMRuntime",True)
    _mapped(mapped,out,r"C:\GAMResults",False)
    command=ET.SubElement(configuration,"LogonCommand")
    ET.SubElement(command,"Command").text=r"powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\GAMInput\run.ps1"
    config=target/"Test-Draft.wsb"
    with config.open("xb") as stream:ET.ElementTree(configuration).write(stream,encoding="utf-8",xml_declaration=True)
    _write(target/"run.json",dict(format=1,draft=name,commit=doc["commit"],source_sha256=digest,
                                  runtime_sha256=manifest_sha,input_sha256=_digest_tree(inp),
                                  config_sha256=hashlib.sha256(config.read_bytes()).hexdigest()))
    return config


def _test_result(root,run_name):
    target=_ordinary(root/"runs"/_name(run_name))
    run=_json(target/"run.json")
    if set(run)!={"format","draft","commit","source_sha256","runtime_sha256","input_sha256","config_sha256"} or run["format"]!=1:
        raise ValueError("Test run identity differs")
    source,doc=_draft(root,run["draft"])
    if (doc["commit"]!=run["commit"] or _digest_tree(source)!=run["source_sha256"] or
            _digest_tree(target/"input")!=run["input_sha256"] or
            hashlib.sha256(_ordinary(target/"Test-Draft.wsb",True).read_bytes()).hexdigest()!=run["config_sha256"]):
        raise ValueError("Draft or test snapshot changed since test preparation")
    out=_ordinary(target/"results")
    code=_ordinary(out/"exit-code.txt",True)
    if code.stat().st_size>64 or code.read_text().strip()!="0":raise ValueError("Isolated tests did not succeed")
    xml=_ordinary(out/"results.xml",True)
    if xml.stat().st_size>32*1024*1024:raise ValueError("Test report exceeds bound")
    raw=xml.read_bytes()
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():raise ValueError("Unsafe test report")
    report=ET.fromstring(raw)
    if report.tag not in ("testsuites","testsuite"):raise ValueError("Unexpected test report format")
    cases=report.findall(".//testcase")
    if not cases or any(case.find("failure") is not None or case.find("error") is not None for case in cases):
        raise ValueError("No passing isolated test suite")
    skipped=sum(case.find("skipped") is not None for case in cases)
    if skipped==len(cases):raise ValueError("No executed passing tests")
    result=dict(format=1,run=run_name,source_sha256=run["source_sha256"],input_sha256=run["input_sha256"],
                results_sha256=hashlib.sha256(raw).hexdigest(),passed=len(cases)-skipped,skipped=skipped)
    return target,run,result


def review_test(root,password,run_name,*,confirmed=False):
    if confirmed is not True:raise PermissionError("Explicit review of isolated test results required")
    root=authenticate(root,password)
    target,_,result=_test_result(root,run_name)
    _write(target/"review.json",result)
    return result


def make_live(root,password,run_name,*,candidate,candidate_sha,known_good,known_good_sha,
              destination,edition,current,asset_url,expires,channel,private_key,confirmed=False):
    """Prepare a signed local release only; existing updater manages deployment.

    The owner closes the actual Standard/Portable application first. Its
    existing native package lease prevents concurrent launch during local
    signing. Known-good runtime stays untouched for rollback. No feed upload.
    """
    if confirmed is not True:raise PermissionError("Explicit Make Live approval required")
    root=authenticate(root,password)
    target,run,result=_test_result(root,run_name)
    if _json(target/"review.json")!=result:
        raise ValueError("Reviewed test result differs from current evidence")
    source,_=_draft(root,run["draft"])
    candidate=_ordinary(candidate);known_good=_ordinary(known_good)
    destination=_new(destination)
    for a,b in ((root,candidate),(root,known_good),(root,destination),
                (candidate,known_good),(candidate,destination),(known_good,destination)):
        _separate(a,b)
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    from tools.prepare_signed_release import prepare_release
    # Check sealed contents and exact tested code. No application package
    # is signed if it differs from the reviewed draft or its tested runtime.
    if candidate_sha!=run["runtime_sha256"]:
        raise ValueError("Candidate runtime was not the runtime used in isolated testing")
    verify_payload(candidate,candidate_sha,expected_edition=edition)
    if _digest_tree(source/"src/game_archive_manager")!=_digest_tree(candidate/"app/site/game_archive_manager"):
        raise ValueError("Candidate source differs from reviewed draft")
    with package_use_lock(known_good):
        verify_payload(known_good,known_good_sha,expected_edition=edition,expected_version=current)
        # Revalidate receipt and draft after acquiring the live package lease.
        if _test_result(root,run_name)[2]!=result:
            raise ValueError("Reviewed test result changed")
        return prepare_release(candidate,destination,candidate_sha,edition=edition,current=current,
                               asset_url=asset_url,expires=expires,channel=channel,private_key=private_key,confirmed=True)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace",type=Path,required=True)
    sub=parser.add_subparsers(dest="action",required=True)
    sub.add_parser("initialize")
    draft=sub.add_parser("save-draft")
    draft.add_argument("--repo",type=Path,required=True);draft.add_argument("--commit",required=True);draft.add_argument("--name",required=True)
    test=sub.add_parser("test-changes")
    for name in ("name","run-name","manifest-sha"):test.add_argument("--"+name,required=True)
    for name in ("runtime","dependencies"):test.add_argument("--"+name,type=Path,required=True)
    review=sub.add_parser("review-test")
    review.add_argument("--run-name",required=True);review.add_argument("--confirmed",action="store_true")
    publish=sub.add_parser("make-live")
    for name in ("candidate","known-good","destination","key"):publish.add_argument("--"+name,type=Path,required=True)
    for name in ("run-name","candidate-sha","known-good-sha","current","asset-url","manifest-url","notes-url","expires","public-key"):
        publish.add_argument("--"+name,required=True)
    publish.add_argument("--edition",choices=("standard","portable"),required=True)
    publish.add_argument("--confirmed",action="store_true")
    args=parser.parse_args(argv)
    password=getpass.getpass("Owner password: ")
    if args.action=="initialize":
        if password!=getpass.getpass("Repeat owner password: "):raise ValueError("Passwords differ")
        result=initialize(args.workspace,password)
    elif args.action=="save-draft":
        result=create_draft(args.workspace,password,args.repo,args.commit,args.name)
    elif args.action=="test-changes":
        result=prepare_test(args.workspace,password,args.name,args.run_name,args.runtime,args.manifest_sha,args.dependencies)
        print("Open this .wsb file on a Windows Sandbox-enabled computer; no host production paths are mapped.")
    elif args.action=="review-test":
        result=review_test(args.workspace,password,args.run_name,confirmed=args.confirmed)
    else:
        if not args.confirmed:raise PermissionError("Explicit Make Live approval required")
        # Authenticate before requesting or reading the separate signing key.
        root=authenticate(args.workspace,password)
        key=_ordinary(args.key,True)
        if key.stat().st_size>65536:raise ValueError("Signing key exceeds size bound")
        for other in (root,_ordinary(args.candidate),_ordinary(args.known_good),args.destination.absolute()):
            _separate(key,other)
        from urllib.parse import urlsplit
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from game_archive_manager.core.release_channel import ReleaseChannel
        from game_archive_manager.library.authorized_transport import AccessRule
        if not _SHA.fullmatch(args.public_key):raise ValueError("Independently approved Ed25519 public key required")
        def rule(url):
            parsed=urlsplit(url)
            return AccessRule(parsed.netloc,parsed.path,"Explicit owner-approved release distribution")
        channel=ReleaseChannel(args.manifest_url,args.notes_url,bytes.fromhex(args.public_key),
                               tuple(rule(u) for u in (args.manifest_url,args.notes_url,args.asset_url)))
        signing=load_pem_private_key(key.read_bytes(),password=getpass.getpass("Signing key passphrase: ").encode())
        result=make_live(root,password,args.run_name,candidate=args.candidate,candidate_sha=args.candidate_sha,
                         known_good=args.known_good,known_good_sha=args.known_good_sha,destination=args.destination,
                         edition=args.edition,current=args.current,asset_url=args.asset_url,expires=args.expires,
                         channel=channel,private_key=signing,confirmed=True)
        print("Local signed candidate prepared; no upload or live installation performed.")
    print(result)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
