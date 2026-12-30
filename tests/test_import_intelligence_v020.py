"""Read-only regression cases for intelligence v0.2, based on screenshot examples."""
from __future__ import annotations

import csv
from hashlib import sha256
from pathlib import Path
import pytest

from game_archive_manager.library.auto_review import (
    classify_import, NEW_GAME, SIMILAR_TITLE, EXACT_VERSION, OTHER_PLATFORM, SOURCE_REVIEW
)
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_intelligence_rules import (
    import_status_intent, legacy_incomplete, title_relation
)
from game_archive_manager.library.import_review_model import ImportReviewSession


def write_csv(tmp_path, rows, *, packages=False):
    path = tmp_path / 'input.csv'
    with path.open('w', encoding='utf-8', newline='') as out:
        w=csv.writer(out)
        w.writerow(['Game Title','Platform','Downloaded / Archived',
                    'Master Games Covered','Logical Games Covered'])
        for title,platform,status,*rest in rows:
            w.writerow([title, platform, status]+list(rest or ('','')))
    return path


def classify(tmp_path, rows, existing=()):
    f = write_csv(tmp_path, rows)
    plan = prepare_import(f, existing_versions=existing)
    return plan, classify_import(plan, existing_versions=existing)


@pytest.mark.parametrize('left,right', [
    ('Ape Escape', 'Ape Escape 2'),
    ('Ape Escape 2', 'Ape Escape 3'),
    ("Baldur's Gate: Dark Alliance", "Baldur's Gate: Dark Alliance II"),
    ('Castlevania: Aria of Sorrow', 'Castlevania: Dawn of Sorrow'),
    ('Batman: Arkham Asylum - Game of the Year Edition',
     'Batman: Arkham City - Game of the Year Edition'),
    ('Portal', 'Portal 2'),
    ('Kingdom Hearts', 'Kingdom Hearts II'),
    ('Final Fantasy VII', 'Final Fantasy VIII'),
])
def test_distinct_series_games_stay_bulk_eligible(tmp_path, left, right):
    plan, report = classify(tmp_path, [(left,'PS2','Yes'),(right,'PS2','Yes')])
    assert report.safe_new_rows == (2,3)
    assert all(r.category == NEW_GAME for r in report.rows)
    assert all(r.recommendation == 'create_game' for r in report.rows)
    assert all(r.archival_intent == 'imported_verified' for r in plan.rows)


@pytest.mark.parametrize('a,b', [
    ('Persona 5', 'Persona 5 Royal'),
    ('Resident Evil 4', 'Resident Evil 4 Remake'),
    ('The Last of Us', 'Last of Us'),
    ('Example Game', 'Example Gmae'),
    ('Kingdom Hearts Final Mix', 'Kingdom Hearts'),
])
def test_genuinely_ambiguous_titles_require_review(tmp_path, a, b):
    _p, report = classify(tmp_path, [(a,'PS3','No'), (b,'PS3','No')])
    assert report.safe_new_rows == ()
    assert {r.category for r in report.rows} == {SIMILAR_TITLE}


@pytest.mark.parametrize('status', [
    'Downloading','Downloading 98%', '98%', '0%', '17.5%', '100%',
    'Failed', 'Failed: network issue', 'Paused', 'Partial', 'Interrupted',
    'queued', 'resuming'
])
def test_legacy_incomplete_statuses_accepted_as_pending_without_deletion(tmp_path,status):
    f=write_csv(tmp_path,[('Old Game','PS1',status)])
    data=f.read_bytes()
    p=prepare_import(f)
    row=p.rows[0]
    assert row.original_status == status
    assert row.archival_intent == 'pending'
    assert row.resolution == 'proposed_new'
    assert row.warnings == ()
    assert legacy_incomplete(status)
    assert f.read_bytes()==data
    assert classify_import(p,existing_versions=()).safe_new_rows==(2,)
    assert ImportReviewSession.can_create(row)


@pytest.mark.parametrize('status,expected', [
    ('Yes','imported_verified'),('Verified','imported_verified'),('No','pending'),
    ('pending','pending'),('maybe','review_status'),('', 'review_status'),
    ('101%','review_status'),('unrelated', 'review_status'),
])
def test_status_boundaries_not_assumed_verified(status,expected):
    assert import_status_intent(status) == expected


def test_imported_verified_without_physical_archive_is_safe_new(tmp_path):
    plan, report=classify(tmp_path,[("Baldur's Gate: Dark Alliance", 'PS2', 'Verified')])
    assert plan.rows[0].archival_intent=='imported_verified'
    assert report.safe_new_rows == (2,)
    assert plan.rows[0].resolution=='proposed_new'


def test_exact_duplicate_same_platform_still_blocks(tmp_path):
    _plan, r=classify(tmp_path,[('Portal 2','PS3','Yes'),('Portal 2','PS3','No')])
    assert r.safe_new_rows==()
    assert [x.category for x in r.rows]==[EXACT_VERSION,EXACT_VERSION]


def test_same_title_other_platform_still_blocked_for_matching(tmp_path):
    _plan,r=classify(tmp_path,[('Portal 2','PS3','Yes'),('Portal 2','PC','No')])
    assert r.safe_new_rows==()
    assert all(x.category==OTHER_PLATFORM for x in r.rows)


def test_compilation_still_requires_explicit_package_mapping(tmp_path):
    p,r=classify(tmp_path,[('Ezio Trilogy','PS3','Yes','AC II | Brotherhood | Revelations','3')])
    assert p.rows[0].resolution=='requires_review'
    assert r.rows[0].category==SOURCE_REVIEW
    assert r.safe_new_rows==()


def test_large_distinct_sequel_family_bulk_eligible(tmp_path):
    rows=[(f'Arcade Legend {i}', 'PS2','No') for i in range(1,65)]
    # A conservative scan limit could flag overloaded candidate pools; 64 < 300.
    p,r=classify(tmp_path,rows)
    assert len(r.safe_new_rows)==64
    assert all(x.category==NEW_GAME for x in r.rows)


def test_read_only_and_stable_order(tmp_path):
    p,r=classify(tmp_path, [('Portal', 'PS2','No'),('Portal 2','PS2','98%')])
    source=Path(p.source_file)
    original=sha256(source.read_bytes()).hexdigest()
    again=classify_import(p,existing_versions=())
    assert again==r
    assert sha256(source.read_bytes()).hexdigest()==original
    assert r.safe_new_rows==(2,3)


def test_roman_and_numeric_same_sequel_not_bulk_new(tmp_path):
    _, report=classify(tmp_path, [('Baldurs Gate Dark Alliance II','PS2','Yes'),
                                 ('Baldurs Gate Dark Alliance 2','PS2','No')])
    assert report.safe_new_rows==()
    assert all(x.category==SIMILAR_TITLE for x in report.rows)
