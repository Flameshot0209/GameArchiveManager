"""Source-only fuzzy suggestions may be bulk-created with explicit confirmation."""
from __future__ import annotations
import csv
from pathlib import Path
import pytest
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.auto_review import classify_import, SIMILAR_TITLE
from game_archive_manager.library.similarity_bulk import eligible_source_similarity_rows


def check(tmp_path, rows, *, existing=(), decisions=None):
    path = tmp_path / 'test.csv'
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(('Game Title','Platform','Downloaded / Archived','Master Games Covered','Logical Games Covered'))
        writer.writerows(rows)
    plan = prepare_import(path, existing_versions=existing)
    report = classify_import(plan,existing_versions=existing)
    return plan,report,eligible_source_similarity_rows(plan,report,decisions or {})


def test_distinct_franchise_entries_can_be_explicitly_bulk_created(tmp_path):
    p,r,eligible=check(tmp_path,[('Hyperdimension Neptunia','PS3','No','','1'),('Hyperdimension Neptunia mk2','PS3','No','','1')])
    assert {i.category for i in r.rows}=={SIMILAR_TITLE}
    assert eligible == (2,3)


def test_remake_variants_stay_separate_not_automatically_merged(tmp_path):
    _,_,eligible=check(tmp_path,[('Silent Hill 2','PS2','Yes','','1'),('Silent Hill 2 Remake','PS5','No','','1')])
    assert eligible==(2,3)


def test_known_library_similar_title_never_bulk_created(tmp_path):
    existing=({'game_id':'g1','version_id':'v1','title':'Persona 5','platform':'PS3'},)
    _,r,eligible=check(tmp_path,[('Persona 5 Royal','PS4','No','','1')],existing=existing)
    assert r.rows[0].candidate_game_ids==('g1',)
    assert eligible==()


def test_exact_source_duplicate_never_eligible(tmp_path):
    _,_,eligible=check(tmp_path,[('Same Game','PS2','No','','1'),('same GAME','ps2','No','','1')])
    assert eligible==()


def test_source_existing_identical_game_other_console_stays_review(tmp_path):
    _,_,eligible=check(tmp_path,[('Example Game','PS2','No','','1'),('Example Game','PSP','Yes','','1')])
    assert eligible==()


def test_preserves_manual_decisions(tmp_path):
    _,_,eligible=check(tmp_path,[('Hyperdimension Neptunia','PS3','No','','1'),('Hyperdimension Neptunia mk2','PS3','No','','1')],decisions={2:'skip'})
    assert eligible==(3,)


def test_bad_status_remains_blocked(tmp_path):
    _,_,eligible=check(tmp_path,[('Hyperdimension Neptunia','PS3','mystery','','1'),('Hyperdimension Neptunia mk2','PS3','No','','1')])
    assert eligible in ((),(3,))


def test_stale_report_rejected(tmp_path):
    p,r,_=check(tmp_path,[('Hyperdimension Neptunia','PS3','No','','1'),('Hyperdimension Neptunia mk2','PS3','No','','1')])
    other=(tmp_path/'another.csv')
    other.write_text('Game Title,Platform,Downloaded / Archived\nAnother,PS2,No\n',encoding='utf-8')
    with pytest.raises(ValueError):
        eligible_source_similarity_rows(prepare_import(other),r,{})


def test_explicit_new_status_and_sequel_titles_not_automatically_merged(tmp_path):
    _, report, eligible = check(tmp_path, [
        ('The Legend of Heroes: Trails in the Sky', 'PSP', 'Yes', '', '1'),
        ('The Legend of Heroes: Trails in the Sky SC', 'PSP', 'Yes', '', '1'),
        ('The Legend of Heroes: Trails in the Sky the 3rd', 'PC', 'No', '', '1'),
    ])
    assert set(eligible).issubset({2,3,4})
    assert all(item.recommendation != 'review_duplicate_version' for item in report.rows)
