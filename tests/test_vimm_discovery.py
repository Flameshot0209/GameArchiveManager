"""Metadata-only source discovery and production UI integration."""
import time
import pytest

from game_archive_manager.library.archive_matching import VersionName, ScopedAlias
from game_archive_manager.library.vimm_discovery import (discover, parse_listing, listing_url,
    ROBOTS, _MetadataScope, DiscoveryMatch)

HEADER = "<table><tr><th>Title</th><th>Region</th><th>Version</th><th>Size</th></tr>"
def row(key, title, region="USA", revision="1.0", size=""):
    return (f'<tr><td><a href="/vault/{key}">{title}</a></td>'
            f'<td><img class="flag" title="{region}"></td><td>{revision}</td><td>{size}</td></tr>')

def test_discovery_scopes_requests_normalizes_and_never_authorizes(tmp_path):
    versions = (VersionName("g1","v1","The Adventure","PS2"),
                VersionName("g2","v2","Original Name","PS2","Special"),
                VersionName("g3","v3","4 Missing","PS2"))
    aliases = (ScopedAlias("g2","Other Name","PS2"),ScopedAlias("g2","Wrong Platform","PS3"))
    seen = []
    clock = [0.]
    def fetch(url, *, max_bytes):
        seen.append((url,clock[0]))
        if url == ROBOTS:
            return b"User-agent: *\\nDisallow:\\n".replace(b"\\n",b"\n")
        if url == listing_url("PS2","A"):
            return (HEADER+row(1,"Adventure, The",size="2 MB")+"</table>").encode()
        if url == listing_url("PS2","O"):
            return (HEADER+row(2,"Other Name")+row(3,"Other Name","Europe")+"</table>").encode()
        return (HEADER+"</table>").encode()
    results = discover("PS2",versions,aliases,fetch=fetch,clock=lambda:clock[0],
                       wait=lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    assert results[0].status == "Listing found - review"
    assert results[0].candidates[0].size == "2 MB"
    assert results[1].status == "Edition needs review" and len(results[1].candidates)==2
    assert results[2].status == "No matching listing"
    assert set(url for url,_ in seen)=={ROBOTS,*(listing_url("PS2",s) for s in ("#","A","O","T"))}
    assert all(b[1]-a[1]>=1.5 for a,b in zip(seen,seen[1:]))
    assert not _MetadataScope("PS2").permits("https://dl.vimm.net/anything")
    assert not _MetadataScope("PS2").permits("https://vimm.net/vault/1")
    assert not _MetadataScope("PS2").permits(listing_url("PS2","A")+"?extra=1")
    assert not hasattr(results[0].candidates[0],"url")


def test_disallowed_and_changed_pages_fail_closed():
    version = VersionName("g","v","Adventure","PS2")
    calls=[]
    def denied(url, **kwargs):
        calls.append(url)
        return b"User-agent: *\\nDisallow: /\\n".replace(b"\\n",b"\n")
    with pytest.raises(PermissionError):
        discover("PS2",[version],(),fetch=denied,wait=lambda _:None)
    assert calls == [ROBOTS]
    with pytest.raises(ValueError,match="format changed"):
        parse_listing(b"<html>Access denied</html>")
    with pytest.raises(ValueError):
        discover("PS5",[VersionName("g","v","A","PS5")],(),fetch=denied)
    with pytest.raises(InterruptedError):
        discover("PS2",[version],(),fetch=denied,cancelled=lambda:True)
    assert calls == [ROBOTS]


def test_production_discovery_dialog_keeps_matches_advisory():
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library.vimm_discovery_dialog import VimmDiscoveryDialog
    app=QApplication.instance() or QApplication([])
    version=VersionName("g","v","Synthetic Game","PS2")
    dialog=VimmDiscoveryDialog("PS2",(version,),(),discoverer=lambda *args,**kwargs:
        (DiscoveryMatch("v","Synthetic Game",(),"No matching listing"),))
    deadline=time.monotonic()+5
    try:
        while dialog.worker.isRunning() and time.monotonic()<deadline:
            app.processEvents()
            time.sleep(.01)
        app.processEvents()
        assert not dialog.worker.isRunning()
        assert dialog.table.rowCount()==1
        assert dialog.table.item(0,3).text()=="No matching listing"
        assert "No files were queued or downloaded" in dialog.status.text()
    finally:
        dialog.worker.cancel.set()
        dialog.worker.wait(5000)
        dialog.close()


def test_catalog_cannot_override_disallowed_vimm_download_hosts():
    from game_archive_manager.library.authorized_transport import AccessRule, require_archive_source
    for host in ("vimm.net","dl.vimm.net","dl2.vimm.net","dl3.vimm.net"):
        with pytest.raises(PermissionError, match="not authorized"):
            require_archive_source("https://"+host+"/file", (AccessRule(host,"/","robots metadata only"),))
    require_archive_source("https://authorized.invalid/file",
        (AccessRule("authorized.invalid","/file","explicit synthetic permission"),))
