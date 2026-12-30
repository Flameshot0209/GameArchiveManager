"""Owner developer utility: isolated fixture sources; never live data."""
import json
from pathlib import Path
import subprocess
import shutil
import xml.etree.ElementTree as ET
import pytest
from tools.owner_development import initialize,authenticate,create_draft,prepare_test,review_test
from test_package_maintenance import package

PASSWORD="a synthetic local password"


@pytest.fixture
def owner(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("Git-dependent owner workstation tests require Git; run on qualified developer host")
    root=initialize(tmp_path/"owner",PASSWORD)
    repo=tmp_path/"repo";repo.mkdir()
    subprocess.run(["git","init","-q",str(repo)],check=True)
    for name in ("src","tests","tools","scripts/windows"):
        folder=repo/name;folder.mkdir(parents=True);(folder/"example.py").write_text("pass")
    pkg=repo/"src/game_archive_manager";pkg.mkdir()
    (pkg/"__init__.py").write_text('__version__ = "1.1.0"\n',encoding="utf-8")
    (repo/"pyproject.toml").write_text("[project]\nname='fixture'\n")
    (repo/"requirements-dev.txt").write_text("pytest")
    (repo/"private.bin").write_bytes(b"private production fixture")
    subprocess.run(["git","-C",str(repo),"add","."],check=True)
    subprocess.run(["git","-C",str(repo),"-c","user.name=Fixture","-c","user.email=fixture@localhost","commit","-qm","fixture"],check=True)
    commit=subprocess.check_output(["git","-C",str(repo),"rev-parse","HEAD"],text=True).strip()
    (repo/"src/example.py").write_text("dirty source")
    return root,repo,commit


def test_authentication_and_explicit_committed_draft(owner):
    root,repo,commit=owner
    assert PASSWORD not in (root/"owner.json").read_text()
    with pytest.raises(PermissionError):create_draft(root,"wrong synthetic password",repo,commit,"draft")
    assert not list((root/"drafts").iterdir())
    source=create_draft(root,PASSWORD,repo,commit,"draft")
    assert (source/"src/example.py").read_text()=="pass"
    assert (source/"tools/example.py").read_text()=="pass"
    assert not (source/"private.bin").exists()
    assert (repo/"src/example.py").read_text()=="dirty source"
    with pytest.raises(ValueError):create_draft(root,PASSWORD,repo,commit,"draft")
    with pytest.raises(ValueError):create_draft(root,PASSWORD,repo,"HEAD","other")
    with pytest.raises(ValueError):create_draft(root,PASSWORD,repo,commit,"../escape")


def make_run(owner,tmp_path):
    root,repo,commit=owner
    source=create_draft(root,PASSWORD,repo,commit,"draft")
    runtime=tmp_path/"runtime";manifest=package(runtime,"new")
    (runtime/"GAM-data").mkdir();(runtime/"GAM-data/private.sqlite").write_bytes(b"private")
    deps=tmp_path/"deps";deps.mkdir()
    for name in ("pytest","_pytest","pluggy","packaging","iniconfig","pygments"):
        d=deps/name;d.mkdir();(d/"__init__.py").write_text("pass")
    meta=deps/"pytest-9.1.1.dist-info";meta.mkdir();(meta/"METADATA").write_text("Name: pytest")
    (deps/"private.txt").write_text("private")
    config=prepare_test(root,PASSWORD,"draft","run",runtime,manifest,deps)
    return source,runtime,deps,config


def test_isolated_config_mapping_and_snapshot(owner,tmp_path):
    source,runtime,deps,config=make_run(owner,tmp_path)
    doc=ET.parse(config).getroot()
    for key in ("Networking","ClipboardRedirection","PrinterRedirection","AudioInput","VideoInput","vGPU"):
        assert doc.findtext(key)=="Disable"
    folders=doc.findall("./MappedFolders/MappedFolder")
    mapping={f.findtext("SandboxFolder"):(Path(f.findtext("HostFolder")),f.findtext("ReadOnly")) for f in folders}
    assert set(mapping)=={r"C:\GAMInput",r"C:\GAMRuntime",r"C:\GAMResults"}
    assert mapping[r"C:\GAMRuntime"]==(runtime/"app","true")
    assert mapping[r"C:\GAMInput"][1]=="true"
    assert mapping[r"C:\GAMResults"][1]=="false"
    assert not (config.parent/"input/deps/private.txt").exists()
    assert (config.parent/"input/deps/pytest-9.1.1.dist-info/METADATA").is_file()
    assert not (config.parent/"input/source/private.bin").exists()
    assert (runtime/"GAM-data/private.sqlite").read_bytes()==b"private"
    assert "verify_payload" in (config.parent/"input/run_tests.py").read_text()
    assert (config.parent/"input/source/src/example.py").read_text()=="pass"


@pytest.mark.parametrize("mode",["success","failed","no_tests","stale","config_changed","snapshot_changed","unapproved"])
def test_test_review_bound_to_draft(owner,tmp_path,mode):
    root,_,_=owner
    source,_,_,config=make_run(owner,tmp_path)
    out=config.parent/"results"
    (out/"exit-code.txt").write_text("1" if mode=="failed" else "0")
    (out/"results.xml").write_text("<testsuite/>" if mode=="no_tests" else "<testsuite><testcase name='a'/></testsuite>")
    if mode=="stale":(source/"src/example.py").write_text("changed")
    if mode=="config_changed":config.write_text("<Configuration/>")
    if mode=="snapshot_changed":(config.parent/"input/run_tests.py").write_text("changed")
    if mode=="success":
        assert review_test(root,PASSWORD,"run",confirmed=True)["passed"]==1
        with pytest.raises(FileExistsError):review_test(root,PASSWORD,"run",confirmed=True)
    else:
        with pytest.raises((PermissionError,ValueError)):review_test(root,PASSWORD,"run",confirmed=mode!="unapproved")
        assert not (config.parent/"review.json").exists()

@pytest.mark.parametrize("mode",["success","busy","wrong_password","unreviewed","wrong_runtime","unapproved","changed_draft"])
def test_make_live_local_only_and_guarded(owner,tmp_path,mode):
    from datetime import datetime,timedelta,timezone
    from hashlib import sha256
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from game_archive_manager.core.release_channel import ReleaseChannel
    from game_archive_manager.library.authorized_transport import AccessRule
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    from tools.owner_development import make_live
    root,_,_=owner
    source,runtime,_,config=make_run(owner,tmp_path)
    out=config.parent/"results"
    (out/"exit-code.txt").write_text("0")
    (out/"results.xml").write_text("<testsuite><testcase name='a'/></testsuite>")
    if mode!="unreviewed":review_test(root,PASSWORD,"run",confirmed=True)
    known=tmp_path/"known-good";known_sha=package(known,"old")
    (known/"GAM-data").mkdir();(known/"GAM-data/private.bin").write_bytes(b"preserve")
    marker=sha256((runtime/"portable-manifest.json").read_bytes()).hexdigest()
    key=Ed25519PrivateKey.generate()
    channel=ReleaseChannel("https://fixture.invalid/latest.json","https://fixture.invalid/notes",key.public_key().public_bytes_raw(),
                           (AccessRule("fixture.invalid","/","synthetic"),))
    target=tmp_path/"candidate-release"
    kwargs=dict(candidate=runtime,candidate_sha=marker if mode!="wrong_runtime" else "0"*64,
                known_good=known,known_good_sha=known_sha,destination=target,edition="portable",current="1.0.0",
                asset_url="https://fixture.invalid/gam.zip",expires=(datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                channel=channel,private_key=key,confirmed=mode!="unapproved")
    if mode=="changed_draft":(source/"src/game_archive_manager/__init__.py").write_text("changed")
    if mode=="success":
        asset,feed,_=make_live(root,PASSWORD,"run",**kwargs)
        assert asset.is_file() and feed.is_file()
    elif mode=="busy":
        with package_use_lock(known),pytest.raises(RuntimeError,match="already running"):
            make_live(root,PASSWORD,"run",**kwargs)
    else:
        with pytest.raises((ValueError,PermissionError,FileNotFoundError)):
            make_live(root,"wrong synthetic password" if mode=="wrong_password" else PASSWORD,"run",**kwargs)
    assert (known/"GAM-data/private.bin").read_bytes()==b"preserve"
    if mode!="success":assert not target.exists()
