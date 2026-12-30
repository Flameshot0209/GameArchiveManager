import hashlib
import io
import shutil
import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
from game_archive_manager.library.application_profiles import parse_application_profile
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from test_persistent_pipeline import _zip


def test_external_staging_recovery_relocation_and_foreign_folder_refusal(tmp_path):
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    lib=LibraryDatabase(layout.library_database())
    lib.initialize()
    DigitalArchive(layout.library_database()).initialize()
    version=lib.list_versions(lib.create_game("Synthetic","PS2"))[0]["id"]
    staging=tmp_path/"downloads"
    dest=tmp_path/"archive"
    staging.mkdir()
    dest.mkdir()
    unrelated=staging/"user.zip"
    unrelated.write_bytes(b"preserve")
    payload=_zip()
    class Transport:
        def open(self,url,*,max_bytes):
            return io.BytesIO(payload)
    release=AuthorizedRelease(version,"Synthetic","PS2","","https://fixture.invalid/allowed/game.zip",
                              hashlib.sha256(payload).hexdigest())
    args=dict(layout=layout,destination=dest,staging=staging,releases=[release],
              access_rules=[AccessRule("fixture.invalid","/allowed/","synthetic")],
              artwork_resolver=ArtworkResolver([],lambda *a,**k:None),may_use_artwork=lambda _:False,
              max_download_bytes=4096,max_extracted_bytes=4096,transport=Transport())
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        assert job.request["staging"]==session.staging_binding
        session.pipeline.run_next("download",session._download)
        assert session.pipeline.jobs()[0].stage=="extract"
        assert (staging/job.job_id/"payload.zip").exists()
        assert not list(layout.directory("staging").iterdir())
    relocated=tmp_path/"relocated-downloads"
    shutil.copytree(staging,relocated)
    foreign=tmp_path/"foreign"
    foreign.mkdir()
    with AcquisitionSession(**{**args,"staging":foreign}) as session:
        session.pipeline.run_next("extract",session._extract)
        assert session.pipeline.jobs()[0].state=="failed"
        assert not list(dest.glob("*/generated.iso"))
    with AcquisitionSession(**{**args,"staging":relocated}) as session:
        session.pipeline.retry(job.job_id)
        session.pipeline.run_next("extract",session._extract)
        assert session.pipeline.jobs()[0].stage=="artwork",session.pipeline.jobs()[0].error
        assert not (relocated/job.job_id/"payload.zip").exists()
        assert (relocated/"user.zip").read_bytes()==b"preserve"
        assert (staging/job.job_id/"payload.zip").read_bytes()==payload
        assert unrelated.read_bytes()==b"preserve"


def test_profile_staging_scope_and_portable_relative_paths(tmp_path):
    from game_archive_manager.library.application_profiles import default_artwork_settings
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    dest=root/"Games"
    staging=root/"Downloads"
    dest.mkdir()
    staging.mkdir()
    data=dict(format=1,destination={"relative":"Games"},staging={"relative":"Downloads"},
        release_rules=[],releases=[],artwork=default_artwork_settings(),
        limits={"download_bytes":4096,"extracted_bytes":4096})
    assert parse_application_profile(layout,data)["staging"]==staging
    for invalid in ({"relative":"Games"},{"absolute":str(layout.root)},
                    {"absolute":str(root)},{"relative":"../Downloads"}):
        with pytest.raises(ValueError):
            parse_application_profile(layout,{**data,"staging":invalid})
    moved=tmp_path/"moved"
    shutil.copytree(root,moved)
    assert parse_application_profile(ApplicationLayout.portable(moved),data)["staging"]==moved/"Downloads"

def test_standard_removal_does_not_touch_external_staging(tmp_path):
    import json
    from game_archive_manager.core.standard_data_removal import remove_standard_data
    from game_archive_manager.library.application_profiles import default_artwork_settings, save_application_profile
    from game_archive_manager.library.destination_anchor import DestinationAnchor
    from test_standard_data_removal import data
    parent,layout,archive=data(tmp_path)
    staging=tmp_path/"external"
    staging.mkdir()
    game=staging/"user.zip"
    game.write_bytes(b"preserve")
    anchor=DestinationAnchor(staging,layout.layout_id,create=True,role="staging")
    marker=anchor.marker
    anchor.close()
    document=dict(format=1,destination={"absolute":str(archive)},staging={"absolute":str(staging)},
        release_rules=[],releases=[],artwork=default_artwork_settings(),
        limits={"download_bytes":4096,"extracted_bytes":4096})
    save_application_profile(layout,document,None)
    remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
    assert not layout.root.exists()
    assert game.read_bytes()==b"preserve" and marker.exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"
