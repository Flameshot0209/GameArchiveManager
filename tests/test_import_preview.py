"""Read-only spreadsheet preview and checklist structure tests."""
from pathlib import Path
import zipfile
from xml.sax.saxutils import escape

import pytest
from game_archive_manager.library.import_preview import preview_file

NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKGREL = 'http://schemas.openxmlformats.org/package/2006/relationships'


def _xlsx(tmp_path, sheet_name='PS3 Checklist', headings=None, title_row=4, data=None):
    headings = headings or ['Downloaded / Archived', 'Game Title(s)', 'Preferred Platform', 'Size Confidence']
    data = data if data is not None else [('No', 'Army of Two', 'PS3', 'Verified')]
    rows = [(title_row, headings)] + [(title_row + i, row) for i, row in enumerate(data, 1)]
    parts = []
    for r, cells in rows:
        inner = ''.join(f'<c r="{chr(65 + i)}{r}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'
                        for i, value in enumerate(cells))
        parts.append(f'<row r="{r}">{inner}</row>')
    xml = f'<worksheet xmlns="{NS}"><sheetData>{"".join(parts)}</sheetData></worksheet>'
    book = f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets><sheet name="{escape(sheet_name)}" sheetId="1" r:id="rId1" /></sheets></workbook>'
    rels = f'<Relationships xmlns="{PKGREL}"><Relationship Id="rId1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    path = tmp_path / 'list.xlsx'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('xl/workbook.xml', book)
        archive.writestr('xl/_rels/workbook.xml.rels', rels)
        archive.writestr('xl/worksheets/sheet1.xml', xml)
    return path


def test_ps3_header_at_row_four_and_no_is_not_verified(tmp_path):
    info = preview_file(_xlsx(tmp_path))
    assert info.header_row == 4
    assert info.data_rows == 1
    assert info.reported_pending == 1
    assert info.reported_completed == 0


def test_verified_size_confidence_not_game_status(tmp_path):
    info = preview_file(_xlsx(tmp_path))
    assert info.columns['size_confidence'] == 'Size Confidence'
    assert info.reported_completed == 0
    assert any('NOT archive verification' in item for item in info.warnings)


def test_completed_yes_is_counted_correctly(tmp_path):
    info = preview_file(_xlsx(tmp_path, data=[('Yes', 'Example', 'PS3', 'Exact')]))
    assert info.reported_completed == 1


def test_compilation_warning(tmp_path):
    headings = ['Archived?', 'Archive Package / Game Title', 'Master Games Covered', 'Preferred Platform']
    info = preview_file(_xlsx(tmp_path, 'GameCube Checklist', headings, 1, [('No', 'Compilation', 'A | B', 'GameCube')]))
    assert info.reported_pending == 1
    assert any('Package/compilation' in warning for warning in info.warnings)


def test_missing_platform_requires_manual_mapping(tmp_path):
    info = preview_file(_xlsx(tmp_path, 'PS5 Checklist', ['Archived?', 'Download Package / Title'], 1, [('Yes','Example')]))
    assert info.columns['platform'] is None
    assert any('explicit platform mapping' in item for item in info.warnings)


def test_csv_with_excel_style_headings(tmp_path):
    path = tmp_path / 'PSP Checklist.csv'
    path.write_text('Downloaded / Archived,Game Title,Preferred Platform,Size Confidence\nNo,Example,PSP,Verified\n', encoding='utf-8')
    info = preview_file(path)
    assert info.data_rows == 1
    assert info.reported_pending == 1
    assert info.source_type == 'csv'


def test_no_inadvertent_writes(tmp_path):
    path = _xlsx(tmp_path)
    before = path.read_bytes()
    preview_file(path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_csv_unmatched_header_fails_safely(tmp_path):
    path = tmp_path / 'random.csv'
    path.write_text('A,B\nExample,No\n', encoding='utf-8')
    with pytest.raises(ValueError, match='manual column mapping'):
        preview_file(path)


def test_unknown_filetype_rejected(tmp_path):
    path = tmp_path / 'something.exe'
    path.write_bytes(b'123')
    with pytest.raises(ValueError, match='Only'):
        preview_file(path)


def test_unknown_status_not_counted_as_verified(tmp_path):
    path = _xlsx(tmp_path, data=[('', 'Example', 'PS3', 'Verified')])
    info = preview_file(path)
    assert info.ambiguous_status_rows == 1
    assert info.reported_completed == 0


def test_nonexistent_path_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        preview_file(tmp_path / 'missing.xlsx')


def test_bad_excel_rejected(tmp_path):
    path = tmp_path / 'broken.xlsx'
    path.write_bytes(b'not a spreadsheet')
    with pytest.raises(ValueError, match='damaged Excel'):
        preview_file(path)


def test_repeatable_results(tmp_path):
    path = _xlsx(tmp_path)
    assert preview_file(path).as_dict() == preview_file(path).as_dict()
