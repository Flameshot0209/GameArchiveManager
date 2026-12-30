import csv
import zipfile
import pytest

from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.application_profiles import save_application_profile, default_artwork_settings, profile_document, parse_application_profile
from game_archive_manager.library.acquisition_session import AcquisitionSession
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.source_corrections import export_bundle, read_corrections, plan_corrections, apply_corrections, snapshot, FIELDS


@pytest.fixture
def configured(tmp_path):
    root=tmp_path/"portable"; root.mkdir()
    dest=tmp_path/"games"; dest.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    lib=LibraryDatabase(layout.library_database()); lib.initialize()
    DigitalArchive(layout.library_database()).initialize()
    vid=lib.list_versions(lib.create_game("Synthetic Adventure","PS2"))[0]["id"]
    other=lib.list_versions(lib.create_game("Existing Match","PS2"))[0]["id"]
    def entry(title,suffix,platform="PS2"):
        return dict(title=title,platform=platform,edition="",url="https://fixture.invalid/allowed/"+suffix,
                    expected_zip_sha256="",expected_download_bytes=100)
    data=dict(format=1,destination={"absolute":str(dest)},
              releases=[entry("Adventure Alternate","one"),entry("Existing Match","two"),entry("Foreign","three","Wii")],
              release_rules=[dict(host="fixture.invalid",path_prefix="/allowed/",permission_reference="synthetic permission")],
              artwork=dict(enabled=[],rules=[],gametdb_index=None,launchbox_index=None,launchbox_access_verified=False),
              limits=dict(download_bytes=4096,extracted_bytes=4096))
    save_application_profile(layout,data,None)
    return layout,lib,vid,other


def correction(session):
    _,_,token,missing,candidates=snapshot(session,"PS2")
    vid,=missing
    key,= [key for key,(_,_,available) in candidates.items() if available]
    return dict(snapshot_id=token,library_version_id=vid,source_id=key,source_search_override="Adventure Alternate",
                confidence="high",needs_review="no",evidence="Synthetic title alternate")


def test_export_approve_reopen_and_retry(configured,tmp_path):
    layout,lib,vid,other=configured
    before=lib.list_games()
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,profile_document(layout)[0])) as session:
        folder=export_bundle(session,"PS2",tmp_path)
        with zipfile.ZipFile(folder/"GAM_Source_Corrections.zip") as archive:
            assert set(archive.namelist())=={"Unmatched_Games.csv","Authorized_Catalog.csv","Vimms_Match_Corrections.csv","README_ChatGPT_Instructions.md"}
        template=read_corrections(folder/"Vimms_Match_Corrections.csv")
        assert len(template)==1 and not plan_corrections(session,"PS2",template)[2]
        row=correction(session)
        output=tmp_path/"returned.csv"
        with output.open("w",newline="",encoding="utf8") as f:
            writer=csv.DictWriter(f,fieldnames=FIELDS); writer.writeheader();writer.writerow(row)
        rows=read_corrections(output)
        reviewed=plan_corrections(session,"PS2",rows)
        assert apply_corrections(session,"PS2",rows,reviewed)==1
        assert session.profile_restart_required
        assert lib.list_games()==before and session.digital.get_record(vid) is None
    data,_=profile_document(layout)
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,data)) as session:
        releases={r.version.version_id:e for r,e in session.prepare("PS2")}
        assert releases[vid].source_search_override=="Adventure Alternate"
        assert releases[vid].title=="Synthetic Adventure" and releases[other].title=="Existing Match"
        assert len(session.queue_console("PS2")[0])==2
        assert all(job.request["expected_download_bytes"]==100 for job in session.pipeline.jobs())


@pytest.mark.parametrize("field,value",[("source_id","invented"),("source_search_override","wrong"),("confidence","low"),
    ("snapshot_id","stale"),("library_version_id","missing"),("evidence","")])
def test_reject_invalid(configured,field,value):
    layout,_,_,_=configured
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,profile_document(layout)[0])) as session:
        row=correction(session);row[field]=value
        with pytest.raises(ValueError):
            plan_corrections(session,"PS2",[row])


def test_stale_library_and_reserved_source_refused(configured):
    layout,lib,vid,other=configured
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,profile_document(layout)[0])) as session:
        row=correction(session)
        _,_,_,_,candidates=snapshot(session,"PS2")
        reserved=next(key for key,(_,e,a) in candidates.items() if e.title=="Existing Match")
        with pytest.raises(ValueError):
            plan_corrections(session,"PS2",[{**row,"source_id":reserved,"source_search_override":"Existing Match"}])
        reviewed=plan_corrections(session,"PS2",[row])
        lib.create_game("New unmatched","PS2")
        with pytest.raises(ValueError):
            apply_corrections(session,"PS2",[row],reviewed)


def test_formula_cells_and_review_evidence(configured):
    from game_archive_manager.library.source_corrections import _safe_cell
    assert _safe_cell("=1+1")=="'=1+1"
    assert _safe_cell("\tplain")=="'\tplain"
    layout,lib,vid,other=configured
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,profile_document(layout)[0])) as session:
        row=correction(session)
        reviewed=plan_corrections(session,"PS2",[row])
        row["evidence"]="Changed explanation"
        with pytest.raises(ValueError):
            apply_corrections(session,"PS2",[row],reviewed)


def test_application_menu_export_and_confirm_import(configured,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QApplication,QDialog,QFileDialog,QMessageBox,QPlainTextEdit
    from game_archive_manager.library.application_acquisition_panel import ApplicationAcquisitionPanel
    app=QApplication.instance() or QApplication([])
    layout,lib,vid,other=configured
    messages=[]
    monkeypatch.setattr(QMessageBox,"information",lambda *args:messages.append(args[2]))
    monkeypatch.setattr(QMessageBox,"warning",lambda *args:pytest.fail(str(args[2])))
    monkeypatch.setattr(QFileDialog,"getExistingDirectory",lambda *args:str(tmp_path))
    with AcquisitionSession(layout=layout,**parse_application_profile(layout,profile_document(layout)[0])) as session:
        panel=ApplicationAcquisitionPanel(session)
        assert panel.export_corrections.isEnabled() and panel.import_corrections.isEnabled()
        panel.export_corrections.click()
        bundle,=tmp_path.glob("GAM-source-corrections-*/GAM_Source_Corrections.zip")
        assert bundle.exists() and str(bundle) in messages
        returned=tmp_path/"returned.csv"
        with returned.open("w",newline="",encoding="utf8") as f:
            writer=csv.DictWriter(f,fieldnames=FIELDS);writer.writeheader();writer.writerow(correction(session))
        monkeypatch.setattr(QFileDialog,"getOpenFileName",lambda *args:(str(returned),"CSV"))
        def reject(dialog):
            assert "Adventure Alternate" in dialog.findChild(QPlainTextEdit).toPlainText()
            assert "Synthetic title alternate" in dialog.findChild(QPlainTextEdit).toPlainText()
            return QDialog.DialogCode.Rejected
        monkeypatch.setattr(QDialog,"exec",reject)
        panel.import_corrections.click()
        assert not session.profile_restart_required
        monkeypatch.setattr(QDialog,"exec",lambda self:QDialog.DialogCode.Accepted)
        panel.import_corrections.click()
        assert session.profile_restart_required and not panel.import_corrections.isEnabled()
        panel.close()
