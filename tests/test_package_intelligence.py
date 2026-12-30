"""Portable, non-GUI regression tests for package relationship planning."""
import csv
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from game_archive_manager.library.package_intelligence import (
    HEADINGS, SourceGame, analyze_package_sources, parse_source_csv, normalize_display_title,
    analyze_csv, analyze_prepared_import, export_review_csv,
)


def s(row, title, console='PS3', group='', covered='', count='1', storage='Yes', status='Yes'):
    return SourceGame(row, title, console, group, covered, count, storage, status)


def csv_source(tmp_path, source):
    path = tmp_path / 'master.csv'
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADINGS)
        for x in source:
            writer.writerow([x.title,x.platform,x.group,x.covered,x.count,x.storage,x.status])
    return path


def test_shared_console_package_auto_membership():
    report = analyze_package_sources((s(2, 'A', group='Trilogy'), s(3,'B',group='Trilogy')))
    assert len(report.proposals)==1
    p=report.proposals[0]
    assert p.membership_auto_approvable
    assert p.evidence == 'repeated_column_i'
    assert [m.game_title for m in p.members]==['A','B']


def test_cross_console_group_needs_review():
    p=analyze_package_sources((s(2,'A',group='T'),s(3,'B','GBA','T')))
    assert not p.proposals[0].membership_auto_approvable
    assert p.summary()['conflicts']==1


def test_column_i_case_and_space_normalized():
    p=analyze_package_sources((s(2,'A',group='The  Bundle'),s(3,'B',group='the bundle ')))
    assert p.summary()['repeated_column_i_groups']==1


def test_column_i_same_as_game_is_release_label():
    assert analyze_package_sources((s(2,'A',group='A'),)).proposals==()


def test_named_singleton_provenance_is_alias_not_package():
    rep=analyze_package_sources((s(2,'Bionic Commando', 'GBA','Capcom Classics Mini Mix'),))
    assert rep.proposals==()
    assert rep.standalone_releases[0].display_title=='Bionic Commando'
    assert rep.standalone_releases[0].release_label=='Capcom Classics Mini Mix'


def test_named_singleton_missing_console_cannot_auto_approve():
    rep=analyze_package_sources((s(2,'Bionic Commando','','Capcom Classics Mini Mix'),))
    assert rep.proposals==() and rep.standalone_releases==()


def test_explicit_collection_pipe_delimiter():
    p=analyze_package_sources((s(57,'Gunvolt Trilogy','PS5',covered='Gunvolt | Gunvolt 2 | Gunvolt 3',count='3'),)).proposals[0]
    assert p.membership_auto_approvable and len(p.members)==3
    assert p.evidence=='explicit_column_c' and p.platform=='PS5'


def test_explicit_collection_semicolon_delimiter():
    p=analyze_package_sources((s(12,'Sonic Ultimate',covered='A; B; C',count='3'),)).proposals[0]
    assert [a.game_title for a in p.members]==['A','B','C']


@pytest.mark.parametrize('covered,count',[
    ('A | B','3'),('A | A','2'),('A',''),('A; B','3'),('','4')
])
def test_invalid_explicit_covered_count_needs_review(covered,count):
    rep=analyze_package_sources((s(2,'collection',covered=covered,count=count),))
    if count and count != '1':
        assert len(rep.proposals)==1
        assert not rep.proposals[0].membership_auto_approvable
    else:
        assert not rep.proposals


def test_mixed_storage_contributions_not_deduplicated():
    p=analyze_package_sources((s(2,'A',group='Medal of Honor',storage='Yes'),
                               s(3,'B',group='Medal of Honor',storage='Yes'))).proposals[0]
    assert p.membership_auto_approvable
    assert p.storage_relationship=='separate_or_unknown'


def test_one_storage_contribution_shared_candidate_only():
    p=analyze_package_sources((s(2,'A',group='Collection',storage='Yes'),
                               s(3,'B',group='Collection',storage='No'))).proposals[0]
    assert p.storage_relationship=='shared_candidate'


def test_preserves_each_source_status():
    p=analyze_package_sources((s(2,'A',group='Collection',status='Yes'),
                               s(3,'B',group='Collection',status='Downloading'))).proposals[0]
    assert [m.original_status for m in p.members]==['Yes','Downloading']


def test_no_implicit_package_from_unlabeled_standalone():
    assert not analyze_package_sources((s(2,'A'),s(3,'B'))).proposals


def test_no_unrelated_cross_package_merge():
    p=analyze_package_sources((s(2,'A',group='P1'),s(3,'B',group='P2')))
    assert p.proposals==()
    assert len(p.standalone_releases)==2
    assert {r.release_label for r in p.standalone_releases}=={'P1','P2'}


def test_reused_source_row_rejected():
    with pytest.raises(ValueError,match='Duplicate source'):
        analyze_package_sources((s(2,'A'),s(2,'B')))


def test_wrong_source_type_rejected():
    with pytest.raises(TypeError):analyze_package_sources(([1,2,3],))


def test_csv_file_roundtrip(tmp_path):
    path=csv_source(tmp_path,[s(2,'A',group='Collection'),s(3,'B',group='Collection')])
    rep=analyze_csv(path)
    assert rep.source_rows==2 and rep.summary()['automatic_member_links']==2
    assert parse_source_csv(path)[1].source_row==3


def test_csv_export_is_additive_read_only(tmp_path):
    path=csv_source(tmp_path,[s(2,'A',group='Collection'),s(3,'B',group='Collection')])
    before=path.read_bytes()
    rep=analyze_csv(path)
    target=tmp_path/'report.csv'
    export_review_csv(rep,target)
    assert path.read_bytes()==before
    with target.open(encoding='utf-8-sig',newline='') as f:
        out=list(csv.DictReader(f))
    assert len(out)==2 and all(x['Auto Approve Membership?']=='Yes' for x in out)
    with pytest.raises(FileExistsError):export_review_csv(rep,target)


def test_csv_bad_headers_fail_closed(tmp_path):
    path=tmp_path/'bad.csv'
    path.write_text('Game Title,Preferred Platform\nA,PS3\n',encoding='utf-8')
    with pytest.raises(ValueError,match='Missing required'):
        analyze_csv(path)


def test_csv_duplicate_headers_fail_closed(tmp_path):
    path=csv_source(tmp_path,[s(2,'A')])
    text=path.read_text()
    path.write_text(text.replace('Game Title,','Game Title,Game Title,',1),encoding='utf-8')
    with pytest.raises(ValueError):analyze_csv(path)


def test_csv_ragged_line_fails_closed(tmp_path):
    path=csv_source(tmp_path,[s(2,'A')])
    with path.open('a',encoding='utf-8') as f:f.write('too,few\n')
    with pytest.raises(ValueError,match='Ragged'):
        analyze_csv(path)


def test_existing_prepared_import_raw_column_inspection():
    headers=('Downloaded / Archived','Game Title','Underlying Master Games Covered',
             'Logical Games Covered','Preferred Platform','Archive Category / Console',
             'Archive Format / Storage Metric','Release / Version / Size Basis','Shared Package / Group',
             'Disc / Media Count','File Size (Source)','Planned Size (Bytes)',
             'Size in MB','Size in GB','Counts Toward Storage?')
    cells=('Yes','Trilogy','A | B','2','PS5','','','','','','','','','','Yes')
    row=SimpleNamespace(source_row=2,raw_cells=cells)
    plan=SimpleNamespace(headers=headers,rows=(row,),source_file='test.csv')
    rep=analyze_prepared_import(plan)
    assert rep.summary()['automatic_member_links']==2


def test_source_row_source_assignment_consistency():
    proposal=analyze_package_sources((s(57,'Bundle',covered='A | B',count='2'),)).proposals[0]
    assert [m.source_row for m in proposal.members]==[57,57]


def test_no_file_import_side_effect(tmp_path):
    path=csv_source(tmp_path,[s(2,'A',group='Coll'),s(3,'B',group='Coll')])
    old=set(tmp_path.iterdir())
    analyze_csv(path)
    assert set(tmp_path.iterdir())==old


def test_explicit_collection_report_export(tmp_path):
    rows=(s(2,'Trilogy',covered='A | B',count='2'),)
    report=analyze_package_sources(rows)
    dest=tmp_path/'report.csv'
    export_review_csv(report,dest)
    with dest.open(encoding='utf-8-sig',newline='') as f:
        contents=list(csv.DictReader(f))
    assert len(contents)==2 and contents[0]['Auto Approve Membership?']=='Yes'


def test_redundant_platform_qualifier_is_display_only():
    assert normalize_display_title('de Blob 2 (DS version)', 'DS') == 'de Blob 2'
    assert normalize_display_title('de Blob 2 (console version)', 'PS3') == 'de Blob 2'
    assert normalize_display_title('Crash of the Titans (GBA version)', 'GBA') == 'Crash of the Titans'
    assert normalize_display_title('de Blob 2 (DS version)', 'PS3') == 'de Blob 2 (DS version)'


def test_editions_and_regional_tags_are_not_stripped():
    assert normalize_display_title('Persona 5 Royal', 'PS4') == 'Persona 5 Royal'
    assert normalize_display_title('Dead Space 2 - Limited Edition', 'PS3') == 'Dead Space 2 - Limited Edition'
    assert normalize_display_title('Final Fantasy IV: The Complete Collection (USA)', 'PSP') == 'Final Fantasy IV: The Complete Collection (USA)'
    assert normalize_display_title('Dragon Quest I (HD-2D Remake)', 'PS5') == 'Dragon Quest I (HD-2D Remake)'


def test_the_inverted_release_title_is_metadata_not_package():
    rep = analyze_package_sources((s(2, 'The Dark Spire', 'DS', 'Dark Spire, The'),))
    assert rep.proposals == ()
    assert rep.standalone_releases[0].display_title == 'The Dark Spire'
    assert rep.standalone_releases[0].release_label == 'Dark Spire, The'


def test_classic_nes_release_prefix_is_not_package():
    rep = analyze_package_sources((s(2, 'The Legend of Zelda', 'GBA',
                                      'Classic NES Series: The Legend of Zelda'),))
    assert rep.proposals == ()
    assert rep.standalone_releases[0].display_title == 'The Legend of Zelda'


def test_distinct_edition_title_with_one_group_label_no_fake_parent():
    rep = analyze_package_sources((s(2, 'Dead Space 2 - Limited Edition', 'PS3',
                                      'Dead Space 2 (Limited Edition)'),))
    assert rep.proposals == ()
    assert rep.standalone_releases[0].display_title == 'Dead Space 2 - Limited Edition'


def test_explicit_multiple_games_and_repeated_group_still_packages():
    rep=analyze_package_sources((
        s(2,'Collection',covered='A | B',count='2'),
        s(3,'C','3DS','Collection B'),
        s(4,'D','3DS','Collection B'),
        s(5,'The Alliance Alive','3DS','Alliance Alive, The'),
    ))
    assert len(rep.proposals)==2
    assert {p.evidence for p in rep.proposals}=={'explicit_column_c','repeated_column_i'}
    assert len(rep.standalone_releases)==1


def test_one_row_with_identical_release_label_no_alias():
    rep = analyze_package_sources((s(2,'A',group='A'),))
    assert rep.proposals == () and rep.standalone_releases == ()


def test_normalized_standalone_no_group_alias_still_preserves_original():
    rep=analyze_package_sources((s(2,'de Blob 2 (console version)',console='PS3'),))
    assert rep.proposals == ()
    assert rep.standalone_releases[0].original_title == 'de Blob 2 (console version)'
    assert rep.standalone_releases[0].display_title == 'de Blob 2'
    assert rep.standalone_releases[0].release_label == ''


def test_aliases_not_multigame_count_or_links():
    rep=analyze_package_sources((s(2,'A',group='Alias A'),s(3,'B',covered='C | D',count='2')))
    assert rep.summary()['auto_approvable_package_relationships']==1
    assert rep.summary()['automatic_member_links']==2
    assert rep.summary()['single_column_i_labels']==1


def test_report_serialization_keeps_aliases_separate():
    rep=analyze_package_sources((s(2,'The Dark Spire','DS','Dark Spire, The'),))
    doc=rep.as_dict()
    assert doc['proposals']==[]
    assert doc['standalone_releases'][0]['release_label']=='Dark Spire, The'
