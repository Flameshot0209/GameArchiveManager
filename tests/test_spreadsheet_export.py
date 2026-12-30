"""Standalone export acceptance tests: never alter source games or the DB."""
from contextlib import closing
import csv
from hashlib import sha256
from pathlib import Path
import sqlite3
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.spreadsheet_export import (
    VERSION_HEADERS, _xml_sheet, export_csv, export_xlsx,
)
from game_archive_manager.library.import_preview import preview_file
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "library.sqlite3"
    l = LibraryDatabase(db)
    l.initialize()
    p = PhysicalCollection(db)
    p.initialize()
    d = DigitalArchive(db)
    d.initialize()
    return tmp_path, db, l, p, d


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def excel_rows(path, sheet_name):
    from game_archive_manager.library.import_preview import (
        _sheet_names_and_files, _shared_strings, _rows_from_sheet,
    )
    with ZipFile(path) as z:
        sheets = dict(_sheet_names_and_files(z))
        data = _rows_from_sheet(z, sheets[sheet_name], _shared_strings(z))
    columns = data[0][1]
    return [dict((columns[i], cells.get(i, "")) for i in columns) for _, cells in data[1:]]


def test_empty_csv_header_only(env):
    tmp, db, *_ = env
    out = tmp / "export.csv"
    r = export_csv(db, out)
    assert (r.logical_games, r.console_versions, r.physical_owner_entries) == (0, 0, 0)
    assert out.exists()
    assert csv_rows(out) == []
    with out.open(encoding="utf-8-sig", newline="") as f:
        assert next(csv.reader(f)) == list(VERSION_HEADERS)


def test_empty_excel_has_five_named_sheets(env):
    tmp, db, *_ = env
    out = tmp / "export.xlsx"
    export_xlsx(db, out)
    with ZipFile(out) as z:
        assert z.testzip() is None
        names = [name for name, _ in __import__("game_archive_manager.library.import_preview", fromlist=["_sheet_names_and_files"])._sheet_names_and_files(z)]
    assert names == ["Master Library", "Console Versions", "Physical Copies", "Verification History", "Import Provenance"]
    assert excel_rows(out, "Master Library") == []


def test_csv_preserves_each_console_version_and_preferred_version(env):
    tmp, db, l, *_ = env
    gid = l.create_game("Example", "PS2")
    l.add_version(gid, "GameCube", "Special")
    export_csv(db, tmp / "export.csv")
    rows = csv_rows(tmp / "export.csv")
    assert len(rows) == 2
    assert {r["Preferred Platform"] for r in rows} == {"PS2", "GameCube"}
    assert all(r["Game ID"] == gid for r in rows)
    assert {r["Is Preferred"] for r in rows} == {"Yes", "No"}
    assert next(r for r in rows if r["Edition"] == "Special")["Preferred Platform"] == "GameCube"


def test_excel_master_one_game_row_versions_multiple(env):
    tmp, db, l, *_ = env
    gid = l.create_game("Kingdom", "PS2")
    l.add_version(gid, "PS3")
    export_xlsx(db, tmp / "out.xlsx")
    games = excel_rows(tmp / "out.xlsx", "Master Library")
    versions = excel_rows(tmp / "out.xlsx", "Console Versions")
    assert len(games) == 1 and games[0]["Game ID"] == gid
    assert games[0]["Console Versions"] == "2"
    assert len(versions) == 2 and {v["Preferred Platform"] for v in versions} == {"PS2", "PS3"}


def test_statuses_are_version_specific_and_historical(env):
    tmp, db, l, p, d = env
    gid = l.create_game("Example", "PSP")
    a = l.list_versions(gid)[0]["id"]
    b = l.add_version(gid, "PS3")
    d.mark_imported_verified(a)
    file = tmp / "game.iso"
    file.write_bytes(b"A" * 1024)
    d.verify_file(b, file)
    file.unlink()  # disconnecting does not remove historical status
    export_csv(db, tmp / "archive.csv")
    rows = {r["Preferred Platform"]: r for r in csv_rows(tmp / "archive.csv")}
    assert rows["PSP"]["Downloaded / Archived"] == "Yes"
    assert rows["PSP"]["Verification Origin"] == "Imported"
    assert rows["PSP"]["SHA-256"] == ""
    assert rows["PSP"]["Actual Size (bytes)"] == ""
    assert rows["PSP"]["File Path"] == ""
    assert rows["PS3"]["Downloaded / Archived"] == "Yes"
    assert rows["PS3"]["Verification Origin"] == "Application"
    assert rows["PS3"]["Actual Size (bytes)"] == "1024"
    assert rows["PS3"]["Actual Size (GB)"] == "1e-06"
    assert len(rows["PS3"]["SHA-256"]) == 64
    assert rows["PS3"]["Hash Matched"] == ""


def test_physical_owners_and_aggregate_counts(env):
    tmp, db, l, p, _ = env
    gid = l.create_game("Example", "PS2")
    first = l.list_versions(gid)[0]["id"]
    second = l.add_version(gid, "PSP")
    p.set_copies(first, "Me", 2)
    p.set_copies(first, "Papi", 1)
    p.set_copies(second, "Me", 3)
    export_xlsx(db, tmp / "out.xlsx")
    games = excel_rows(tmp / "out.xlsx", "Master Library")
    phys = excel_rows(tmp / "out.xlsx", "Physical Copies")
    assert games[0]["Physical Copies"] == "6"
    assert len(phys) == 3
    assert {(v["Platform"], v["Owner"], v["Quantity"]) for v in phys} == {
        ("PS2", "Me", "2"), ("PS2", "Papi", "1"), ("PSP", "Me", "3")}


def test_physical_ownership_not_confused_with_download_state(env):
    tmp, db, l, p, d = env
    gid = l.create_game("Never downloaded", "PS1")
    vid = l.list_versions(gid)[0]["id"]
    p.set_copies(vid, "Me", 2)
    export_csv(db, tmp / "out.csv")
    row = csv_rows(tmp / "out.csv")[0]
    assert row["Physical Copies"] == "2" and row["Downloaded / Archived"] == "No"


def test_import_provenance_and_linked_fields_are_preserved(env):
    tmp, db, l, p, d = env
    source = tmp / "input.csv"
    with source.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Downloaded / Archived", "Game Title", "Preferred Platform", "Size Confidence", "Linked Record", "Vimm's Search"])
        w.writerow(["Yes", "Japanese ゲーム", "PS2", "Verified", "PK-002", "Search term"])
    plan = prepare_import(source)
    execute_approved_import(plan, [ImportDecision(2, "create_game")], database_path=db, backup_directory=tmp / "backup")
    export_xlsx(db, tmp / "out.xlsx")
    out = excel_rows(tmp / "out.xlsx", "Import Provenance")
    assert len(out) == 1
    assert out[0]["Game Title"] == "Japanese ゲーム"
    assert out[0]["Linked Record"] == "PK-002"
    assert out[0]["Vimm's Search"] == "Search term"
    assert out[0]["Size Confidence"] == "Verified"
    assert out[0]["Original Archive Status"] == "Yes"
    assert out[0]["Raw Cells JSON"].startswith("[")
    summary = excel_rows(tmp / "out.xlsx", "Master Library")[0]
    assert summary["Verification Origin"] == "Imported"
    assert summary["Actual Size (bytes)"] == ""  # confidence is not a file size


def test_event_history_export_preserves_both_events(env):
    tmp, db, l, p, d = env
    gid = l.create_game("Example", "PS3")
    vid = l.list_versions(gid)[0]["id"]
    d.mark_imported_verified(vid)
    file = tmp / "game.iso"; file.write_bytes(b"content")
    d.verify_file(vid, file, sha256(b"content").hexdigest())
    export_xlsx(db, tmp / "out.xlsx")
    events = excel_rows(tmp / "out.xlsx", "Verification History")
    assert [e["Origin"] for e in events] == ["imported", "application"]
    current = excel_rows(tmp / "out.xlsx", "Console Versions")
    assert current[0]["Hash Matched"] == "Yes"


def test_csv_formula_injection_is_escaped(env):
    tmp, db, l, *_ = env
    l.create_game('=HYPERLINK("https://evil.example")', 'PS2')
    l.create_game('   @SUM(1,2)', 'PSP')
    export_csv(db, tmp / "out.csv")
    rows = csv_rows(tmp / "out.csv")
    assert all(row["Game Title"].startswith("'") for row in rows)


def test_excel_formula_text_is_not_formula_cell(env):
    tmp, db, l, *_ = env
    l.create_game('=HYPERLINK("https://evil.example")', 'PS2')
    out = tmp / 'out.xlsx'; export_xlsx(db, out)
    with ZipFile(out) as z:
        raw = z.read('xl/worksheets/sheet1.xml')
    xml = ET.fromstring(raw)
    assert not list(xml.iter(f'{{{S}}}f'))
    rows = excel_rows(out, 'Master Library')
    assert rows[0]['Game Title'].startswith('=HYPERLINK')


@pytest.mark.parametrize('ext,fn', [('.csv', export_csv), ('.xlsx', export_xlsx)])
def test_existing_output_is_protected_and_explicit_overwrite_allowed(env, ext, fn):
    tmp, db, l, *_ = env
    out = tmp / ('export' + ext)
    out.write_bytes(b'previous approved export')
    with pytest.raises(FileExistsError): fn(db, out)
    assert out.read_bytes() == b'previous approved export'
    r = fn(db, out, overwrite=True)
    assert r.file_type == ext[1:] and out.stat().st_size > 50
    assert b'previous approved export' not in out.read_bytes()


def test_invalid_output_suffix_rejected(env):
    tmp, db, *_ = env
    with pytest.raises(ValueError): export_csv(db, tmp / 'wrong.xlsx')
    with pytest.raises(ValueError): export_xlsx(db, tmp / 'wrong.csv')


def test_export_missing_parent_rejected_and_not_created(env):
    tmp, db, *_ = env
    with pytest.raises(FileNotFoundError): export_xlsx(db, tmp / 'missing' / 'out.xlsx')
    assert not (tmp / 'missing').exists()


def test_missing_database_not_created(env):
    tmp, db, *_ = env
    missing = tmp / 'missing.sqlite3'
    with pytest.raises(FileNotFoundError): export_csv(missing, tmp / 'out.csv')
    assert not missing.exists() and not (tmp / 'out.csv').exists()


def test_unsupported_newer_schema_rejected(tmp_path):
    db = tmp_path / 'future.sqlite3'
    with closing(sqlite3.connect(db)) as c:
        c.execute('PRAGMA user_version=999')
    with pytest.raises(RuntimeError): export_csv(db, tmp_path / 'out.csv')
    assert not (tmp_path / 'out.csv').exists()


def test_optional_module_tables_can_be_absent(tmp_path):
    db = tmp_path / 'library.sqlite3'
    l = LibraryDatabase(db); l.initialize()
    l.create_game('Only library', 'GBA')
    result = export_xlsx(db, tmp_path / 'minimal.xlsx')
    assert (result.logical_games, result.console_versions, result.physical_owner_entries) == (1, 1, 0)
    assert excel_rows(tmp_path / 'minimal.xlsx', 'Physical Copies') == []


def test_source_database_and_archived_file_are_not_modified(env):
    tmp, db, l, p, d = env
    gid = l.create_game('Example', 'PS2')
    vid = l.list_versions(gid)[0]['id']
    game_file = tmp / 'game.iso'; game_file.write_bytes(b'important game data')
    d.verify_file(vid, game_file)
    before_db = db.read_bytes()
    before_file = game_file.read_bytes()
    export_csv(db, tmp / 'out.csv')
    export_xlsx(db, tmp / 'out.xlsx')
    assert db.read_bytes() == before_db
    assert game_file.read_bytes() == before_file


def test_import_preview_recognizes_exported_csv_and_xlsx(env):
    tmp, db, l, p, d = env
    l.create_game('Fable', 'Xbox')
    a, b = tmp / 'out.csv', tmp / 'out.xlsx'
    export_csv(db, a); export_xlsx(db, b)
    pa, pb = preview_file(a), preview_file(b)
    assert pa.data_rows == 1 and pb.data_rows == 1
    assert pa.reported_pending == pb.reported_pending == 1
    assert prepare_import(a).rows[0].title_or_package == 'Fable'
    assert prepare_import(b).rows[0].title_or_package == 'Fable'


def test_freeze_panes_and_filter_are_present(env):
    tmp, db, *_ = env
    xlsx = tmp / 'out.xlsx'; export_xlsx(db, xlsx)
    with ZipFile(xlsx) as z:
        sheet = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
    assert sheet.find(f'.//{{{S}}}pane').attrib['state'] == 'frozen'
    assert sheet.find(f'{{{S}}}autoFilter') is not None


def test_bad_database_does_not_erase_existing_export(tmp_path):
    db = tmp_path / 'bad.sqlite3'; db.write_text('not sqlite')
    out = tmp_path / 'previous.csv'; out.write_text('valuable export')
    with pytest.raises((sqlite3.DatabaseError, RuntimeError, ValueError)):
        export_csv(db, out, overwrite=True)
    assert out.read_text() == 'valuable export'


def test_xml_control_character_is_stripped_not_export_crash(env):
    tmp, db, l, *_ = env
    l.create_game('Game\x01Name', 'PS2')
    export_xlsx(db, tmp / 'out.xlsx')
    assert excel_rows(tmp / 'out.xlsx', 'Master Library')[0]['Game Title'] == 'GameName'
