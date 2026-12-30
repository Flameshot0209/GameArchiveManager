"""Regression checks for punctuation titles and automatic package-member decisions."""
from __future__ import annotations

import csv
import os
import sqlite3

import pytest

from game_archive_manager.library.auto_review import classify_import, NEW_GAME
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.package_intelligence import HEADINGS


def source(tmp_path, rows):
    p = tmp_path / 'review.csv'
    with p.open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(HEADINGS)
        w.writerows(rows)
    return p


def row(title, console='PS3', group='', covered='', count='1', status='No'):
    return (title, console, group, covered, count, 'Yes', status)


def test_steins_gate_not_a_multigame_source_cell(tmp_path):
    p = source(tmp_path, [row('Steins;Gate', status='Downloading')])
    item = prepare_import(p).rows[0]
    assert item.title_or_package == 'Steins;Gate'
    assert item.resolution == 'proposed_new'
    assert item.archival_intent == 'pending'
    assert classify_import(prepare_import(p), existing_versions=()).safe_new_rows == (2,)


def test_semicolon_separator_still_flags_real_multi_title(tmp_path):
    p = source(tmp_path, [row('Game A; Game B')])
    item = prepare_import(p).rows[0]
    assert item.resolution == 'requires_review'
    assert any('multi-title' in w for w in item.warnings)


def test_multititle_bar_delimiter_still_flagged(tmp_path):
    p = source(tmp_path, [row('Game A | Game B')])
    assert prepare_import(p).rows[0].resolution == 'requires_review'
