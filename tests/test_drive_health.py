import pytest
from game_archive_manager.library.drive_health import observe

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Native Windows volume evidence')

def test_selected_volume_metadata_and_provider_status(tmp_path):
    info=observe(tmp_path,confirmed=True,disk_query=lambda letter:dict(disk='0',bus='USB',health='Healthy',operational='Online'))
    assert info.filesystem and info.volume_id and info.capacity>=info.free>0
    assert info.health=='Healthy' and 'no surface scan' in info.limitation
    with pytest.raises(PermissionError):observe(tmp_path)

def test_unknown_health_is_never_reported_as_healthy(tmp_path):
    def unavailable(letter):raise OSError('permission unavailable')
    info=observe(tmp_path,confirmed=True,disk_query=unavailable)
    assert info.health=='Unknown' and 'health is unknown' in info.limitation


def test_native_provider_reports_status_or_explicit_unknown(tmp_path):
    info=observe(tmp_path,confirmed=True)
    assert info.health and info.operational and info.filesystem
    if info.health=='Unknown':
        assert 'unknown' in info.limitation.lower()
