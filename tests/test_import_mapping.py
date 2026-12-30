"""Read-only column-mapping and import proposal acceptance tests."""

import csv
from hashlib import sha256
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZipFile

import pytest

from game_archive_manager.library.import_mapping import prepare_import

S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
P = 'http://schemas.openxmlformats.org/package/2006/relationships'


def csv_source(tmp_path, headers=None, rows=None):
    headers = headers if headers is not None else [
        'Downloaded / Archived', 'Game Title', 'Preferred Platform',
        'Size Confidence', 'Linked Record', "Vimm's Search"]
    rows = rows if rows is not None else [['No', 'Example Game', 'PS2', 'Verified', '', 'Example Search']]
    path = tmp_path / 'source.csv'
    with path.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def xlsx_source(tmp_path, header_row=4, sheet_name='PS3 Checklist', headers=None, rows=None):
    headers = headers if headers is not None else [
        'Downloaded / Archived', 'Game Title(s)', 'Preferred Platform', 'Size Confidence']
    rows = rows if rows is not None else [['Yes', 'Example Game', 'PS3', 'Verified']]
    rows_xml = []
    for r, cells in [(header_row, headers)] + [(header_row+i, row) for i, row in enumerate(rows,1)]:
        cell_xml = ''.join(
            f'<c r="{chr(65+col)}{r}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'
            for col,value in enumerate(cells))
        rows_xml.append(f'<row r="{r}">{cell_xml}</row>')
    sheet = f'<worksheet xmlns="{S}"><sheetData>{"".join(rows_xml)}</sheetData></worksheet>'
    book = f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets><sheet name="{escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    rel = f'<Relationships xmlns="{P}"><Relationship Id="rId1" Type="{R}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    path = tmp_path / 'source.xlsx'
    with ZipFile(path, 'w') as file:
        file.writestr('xl/workbook.xml', book)
        file.writestr('xl/_rels/workbook.xml.rels', rel)
        file.writestr('xl/worksheets/sheet1.xml', sheet)
    return path


def test_csv_default_columns_and_raw_data(tmp_path):
    plan = prepare_import(csv_source(tmp_path))
    assert len(plan.rows) == 1
    row = plan.rows[0]
    assert row.platform == 'PS2'
    assert row.title_or_package == 'Example Game'
    assert row.archival_intent == 'pending'
    assert row.resolution == 'proposed_new'
    assert row.vimms_search == 'Example Search'
    assert row.raw_cells[3] == 'Verified'
    assert plan.column_mapping['size_confidence'] == 3


def test_excel_row_four_detected_without_guessing(tmp_path):
    plan = prepare_import(xlsx_source(tmp_path))
    assert plan.header_row == 4
    assert plan.worksheet == 'PS3 Checklist'
    assert plan.rows[0].source_row == 5
    assert plan.rows[0].archival_intent == 'imported_verified'


def test_confidence_verified_does_not_verify_game(tmp_path):
    plan = prepare_import(csv_source(tmp_path, rows=[['No', 'A', 'PS2', 'Verified', '', '']]))
    assert plan.rows[0].archival_intent == 'pending'
    assert plan.rows[0].size_confidence == 'Verified'


def test_unknown_status_requires_review_and_never_claims_verified(tmp_path):
    plan = prepare_import(csv_source(tmp_path, rows=[['', 'A', 'PS2', 'Verified', '', '']]))
    assert plan.rows[0].archival_intent == 'review_status'
    assert plan.rows[0].resolution == 'requires_review'


def test_missing_platform_is_rejected_without_explicit_fallback(tmp_path):
    source = csv_source(tmp_path, ['Archived?', 'Download Package / Title'], [['No', 'Example']])
    with pytest.raises(ValueError, match='explicitly choose'):
        prepare_import(source)


def test_explicit_platform_fallback_used(tmp_path):
    source = csv_source(tmp_path, ['Archived?', 'Download Package / Title'], [['Yes', 'Example']])
    plan = prepare_import(source, platform_fallback='PS5')
    assert plan.rows[0].platform == 'PS5'
    assert plan.rows[0].archival_intent == 'imported_verified'
    assert any('fallback' in w.lower() for w in plan.warnings)


def test_compilation_package_never_silently_split(tmp_path):
    source = csv_source(tmp_path,
        ['Archived?', 'Archive Package / Game Title', 'Master Games Covered', 'Preferred Platform', 'Linked Record'],
        [['Yes', 'Collection', 'Game A | Game B', 'GameCube', 'PACK-1']])
    plan = prepare_import(source)
    assert len(plan.rows) == 1
    assert plan.rows[0].covered_games == 'Game A | Game B'
    assert plan.rows[0].linked_record == 'PACK-1'
    assert plan.rows[0].resolution == 'requires_review'


def test_existing_same_title_platform_is_only_candidate(tmp_path):
    source = csv_source(tmp_path)
    plan = prepare_import(source, existing_versions=[
        {'game_id':'original-1', 'title':'Example Game', 'platform':'PS2'}])
    row = plan.rows[0]
    assert row.candidate_game_ids == ('original-1',)
    assert row.resolution == 'requires_review'


def test_existing_same_title_other_platform_is_not_automatically_merged(tmp_path):
    source = csv_source(tmp_path)
    plan = prepare_import(source, existing_versions=[
        {'game_id':'other-1', 'title':'Example Game', 'platform':'PSP'}])
    assert plan.rows[0].candidate_game_ids == ('other-1',)
    assert plan.rows[0].resolution == 'requires_review'


def test_multiple_matching_games_are_ambiguous(tmp_path):
    source = csv_source(tmp_path)
    plan = prepare_import(source, existing_versions=[
        {'game_id':'g2','title':'Example Game','platform':'PS2'},
        {'game_id':'g1','title':'example game','platform':'PSP'}])
    assert plan.rows[0].candidate_game_ids == ('g1','g2')
    assert any('More than one' in w for w in plan.rows[0].warnings)


def test_same_title_different_console_remains_two_rows(tmp_path):
    source = csv_source(tmp_path, rows=[['No','Example','PS2','','',''],['Yes','Example','PSP','','','']])
    plan = prepare_import(source)
    assert len(plan.rows) == 2
    assert {r.platform for r in plan.rows} == {'PS2','PSP'}


def test_same_title_same_platform_is_flagged(tmp_path):
    source = csv_source(tmp_path, rows=[['No','Example','PS2','','',''],['Yes','Example','PS2','','','']])
    plan = prepare_import(source)
    assert plan.rows[1].resolution == 'requires_review'
    assert 'Duplicate title/platform' in ' '.join(plan.rows[1].warnings)


def test_custom_csv_column_names_can_be_mapped_explicitly(tmp_path):
    source = csv_source(tmp_path, ['What','Where','State'], [['Example','PS1','Yes']])
    plan = prepare_import(source, sheet_name='source', header_row=1,
        column_overrides={'title_or_package':'What','platform':'Where','status':'State'})
    assert plan.rows[0].platform == 'PS1'
    assert plan.rows[0].archival_intent == 'imported_verified'


def test_duplicate_column_heading_requires_explicit_index(tmp_path):
    source = csv_source(tmp_path, ['Game Title', 'Game Title', 'Archived?', 'Preferred Platform'],
                        [['A','B','No','PS2']])
    with pytest.raises(ValueError, match='Multiple possible'):
        prepare_import(source)
    plan = prepare_import(source, column_overrides={'title_or_package': 0})
    assert plan.rows[0].title_or_package == 'A'


def test_one_physical_column_cannot_map_two_fields(tmp_path):
    source = csv_source(tmp_path)
    with pytest.raises(ValueError, match='same column'):
        prepare_import(source, column_overrides={'title_or_package': 0, 'status': 0})


def test_missing_title_row_is_not_silently_dropped(tmp_path):
    source = csv_source(tmp_path, rows=[['Yes', '', 'PS2', 'Exact', '', '']])
    plan = prepare_import(source)
    assert len(plan.rows) == 1
    assert plan.rows[0].resolution == 'invalid'


def test_no_source_changes_or_local_library_writes(tmp_path):
    source = csv_source(tmp_path)
    before = source.read_bytes()
    original_files = set(tmp_path.iterdir())
    plan = prepare_import(source)
    assert source.read_bytes() == before
    assert set(tmp_path.iterdir()) == original_files
    assert plan.source_sha256 == sha256(before).hexdigest()


def test_plan_is_json_serializable(tmp_path):
    import json
    plan = prepare_import(csv_source(tmp_path))
    obj = json.loads(json.dumps(plan.as_dict()))
    assert obj['rows'][0]['archival_intent'] == 'pending'


def test_invalid_existing_snapshot_fails(tmp_path):
    with pytest.raises(ValueError, match='snapshot'):
        prepare_import(csv_source(tmp_path), existing_versions=[{'title':'Only Title'}])


def test_read_only_excel_behavior(tmp_path):
    source = xlsx_source(tmp_path)
    before = source.read_bytes()
    result = prepare_import(source)
    assert source.read_bytes() == before
    assert result.source_sha256 == sha256(before).hexdigest()


def test_gamecube_multi_game_package_requires_review(tmp_path):
    source = csv_source(tmp_path, [
        'Complete','Archive Package / Game Title','Master Game(s) Covered',
        'Logical Games Covered','Preferred Platform'], [
        ['No','Compilation','Game A | Game B','2','GameCube']])
    plan = prepare_import(source)
    assert plan.rows[0].covered_games == 'Game A | Game B'
    assert plan.rows[0].covered_count == '2'
    assert plan.rows[0].resolution == 'requires_review'


def test_ps3_separate_release_and_multiple_titles_flagged(tmp_path):
    source = csv_source(tmp_path, [
        'Downloaded / Archived','Game Title(s)','Archive Release / Package',
        'Logical Games Covered','Preferred Platform'], [
        ['No','Game A; Game B','A Collection (USA)','2','PS3']])
    plan = prepare_import(source)
    assert plan.rows[0].archive_package == 'A Collection (USA)'
    assert plan.rows[0].resolution == 'requires_review'
    assert len(plan.rows) == 1


def test_summary_footer_is_invalid_not_a_game(tmp_path):
    source = csv_source(tmp_path, rows=[
        ['No','Example','PC','','',''],
        ['TOTAL EXPECTED STORAGE','','','','','']])
    plan = prepare_import(source)
    assert len(plan.rows) == 2
    assert plan.rows[1].title_or_package == ''
    assert plan.rows[1].resolution == 'invalid'
