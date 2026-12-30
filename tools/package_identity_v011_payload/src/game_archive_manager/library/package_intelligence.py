"""Read-only source-evidence package membership planner.

This module does not alter a PreparedImport, import decisions, database,
spreadsheets, download files, or archives. A membership recommendation is NOT
an authorization to merge logical games or to deduplicate storage.

Two independently supported source shapes:
* repeated nonempty 'Shared Package / Group' (column I) on the same console;
* a collection source row containing a delimited 'Underlying Master Games
  Covered' (column C) whose declared count (column D) matches exactly.

A singleton column-I label is NOT a package: it is release-title provenance
for its single logical game. Release aliases are kept separate from actual
multi-game packages. Same-console membership is an association, never proof
of one shared physical download file.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Sequence
import unicodedata

MAX_BYTES = 30 * 1024 * 1024
MAX_ROWS = 20_000
MAX_COLS = 64

HEADINGS = (
    'Game Title', 'Preferred Platform', 'Shared Package / Group',
    'Underlying Master Games Covered', 'Logical Games Covered',
    'Counts Toward Storage?', 'Downloaded / Archived',
)


def _norm(s: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', str(s)).casefold().split())


def _clean(s: str) -> str:
    return str(s or '').strip()


@dataclass(frozen=True)
class SourceGame:
    source_row: int
    title: str
    platform: str
    group: str
    covered: str
    count: str
    storage: str
    status: str


@dataclass(frozen=True)
class PackageMember:
    game_title: str
    platform: str
    source_row: int
    original_status: str


@dataclass(frozen=True)
class PackageProposal:
    name: str
    platform: str
    evidence: str  # repeated_column_i / explicit_column_c / singleton_column_i
    source_rows: tuple[int, ...]
    members: tuple[PackageMember, ...]
    membership_auto_approvable: bool
    storage_relationship: str  # shared_candidate / separate_or_unknown / unknown
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class StandaloneRelease:
    """Source provenance for one logical game, never a package membership."""
    source_row: int
    original_title: str
    display_title: str
    platform: str
    release_label: str
    reason: str


def normalize_display_title(title: str, platform: str) -> str:
    """Drop only redundant console qualifiers from an individual title.

    Do NOT strip editions, regions, remaster labels or numerical sequel IDs.
    The original title is always retained in StandaloneRelease.original_title.
    """
    title = _clean(title)
    match = re.search(r'\s*\(([^()]*)\s+version\)\s*$', title, re.IGNORECASE)
    if not match:
        return title
    qualifier = _norm(match.group(1))
    console = _norm(platform)
    known_aliases = {
        'nintendo ds': 'ds', 'nds': 'ds', 'nintendo 3ds': '3ds',
        'playstation 2': 'ps2', 'playstation 3': 'ps3',
        'playstation portable': 'psp', 'game boy advance': 'gba',
    }
    qualifier = known_aliases.get(qualifier, qualifier)
    console = known_aliases.get(console, console)
    if qualifier == console and console or qualifier == 'console' and bool(console):
        result = title[:match.start()].rstrip()
        return result or title
    return title


@dataclass(frozen=True)
class PackageReport:
    source: str
    source_rows: int
    proposals: tuple[PackageProposal, ...]
    conflicts: tuple[str, ...]
    standalone_releases: tuple[StandaloneRelease, ...] = ()

    def summary(self) -> dict[str, int]:
        return {
            'source_rows': self.source_rows,
            'auto_approvable_package_relationships': sum(p.membership_auto_approvable for p in self.proposals),
            'automatic_member_links': sum(len(p.members) for p in self.proposals if p.membership_auto_approvable),
            'explicit_collection_rows': sum(p.evidence == 'explicit_column_c' for p in self.proposals),
            'repeated_column_i_groups': sum(p.evidence == 'repeated_column_i' for p in self.proposals),
            'single_column_i_labels': sum(bool(a.release_label) for a in self.standalone_releases),
            'title_normalizations': sum(a.original_title != a.display_title for a in self.standalone_releases),
            'needs_review': sum(not p.membership_auto_approvable for p in self.proposals),
            'conflicts': len(self.conflicts),
        }

    def as_dict(self) -> dict:
        return {'source': self.source, 'summary': self.summary(),
                'proposals': [asdict(p) for p in self.proposals],
                'standalone_releases': [asdict(a) for a in self.standalone_releases],
                'conflicts': list(self.conflicts)}


def parse_source_csv(path: str | Path) -> tuple[SourceGame, ...]:
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError('Input does not exist or exceeds 30 MiB')
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        rdr = csv.DictReader(f)
        if rdr.fieldnames is None or not set(HEADINGS).issubset(rdr.fieldnames):
            raise ValueError('Missing required Master Archive package columns')
        if len(rdr.fieldnames) > MAX_COLS or len(rdr.fieldnames) != len(set(rdr.fieldnames)):
            raise ValueError('Unacceptable or duplicate CSV columns')
        result = []
        for rowno, row in enumerate(rdr, 2):
            if rowno > MAX_ROWS:
                raise ValueError('Too many CSV rows')
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f'Ragged CSV record at row {rowno}')
            result.append(SourceGame(
                rowno, *(_clean(row[k]) for k in HEADINGS),
            ))
    return tuple(result)


def _members_from_covered(covered: str, count: int) -> tuple[str, ...]:
    if ' | ' in covered:
        parts = covered.split(' | ')
    elif '; ' in covered:
        parts = covered.split('; ')
    else:
        parts = [covered]
    names = tuple(_clean(x) for x in parts)
    if len(names) != count or any(not t for t in names) or len({_norm(t) for t in names}) != len(names):
        return ()
    return names


def analyze_package_sources(source_rows: Sequence[SourceGame], *, source: str = '<in-memory>') -> PackageReport:
    """Build explainable suggestions; never auto-import anything.

    Approval requires: same source group+console, or an explicit covered list
    whose parsed distinct count equals column D. Conflicting console labels are
    blocked. The source title is not automatically converted into a game.
    """
    if len(source_rows) > MAX_ROWS:
        raise ValueError('Too many rows')
    if not all(isinstance(r, SourceGame) for r in source_rows):
        raise TypeError('Expected SourceGame instances')
    if len({r.source_row for r in source_rows}) != len(source_rows):
        raise ValueError('Duplicate source row numbers')
    proposals: list[PackageProposal] = []
    conflicts: list[str] = []
    standalone: list[StandaloneRelease] = []
    indexed: dict[str, list[SourceGame]] = {}
    for r in source_rows:
        if r.group:
            indexed.setdefault(_norm(r.group), []).append(r)

    # Shared group names: same console means automatic membership association.
    # Never imply all group rows share one downloaded file.
    for _group_key, members in indexed.items():
        name = members[0].group
        consoles = {_norm(r.platform) for r in members}
        has_mismatch = len(consoles) != 1 or '' in consoles
        if len(members) == 1:
            # Never turn one title's alternative store/release name into a
            # parent package. Explicit multi-game C/D records are parsed below.
            continue
        evidence = 'repeated_column_i'
        approvable = not has_mismatch and all(r.title for r in members)
        reasons = ('Shared group label and matching console: membership can be accepted without title recognition.',)
        if has_mismatch:
            reasons += ('Same group label is used across different or missing consoles; manual review required.',)
            conflicts.append(f'{name}: mismatched consoles in source rows '+
                             ', '.join(str(r.source_row) for r in members))
        # If multiple rows each contribute independent storage, grouping must
        # NOT collapse them into a single physical archive.
        contributions = sum(_norm(r.storage) in {'yes', 'true', '1'} for r in members)
        storage = ('separate_or_unknown' if contributions > 1 else
                   'shared_candidate' if len(members) > 1 and contributions == 1 else 'unknown')
        if contributions > 1:
            reasons += ('Multiple rows independently count toward storage; preserve separate archive records and sizes.',)
        proposals.append(PackageProposal(
            name, members[0].platform if not has_mismatch else '',
            evidence, tuple(r.source_row for r in members),
            tuple(PackageMember(r.title, r.platform, r.source_row, r.status) for r in members),
            approvable, storage, reasons,
        ))

    # Alternative names and redundant version suffixes belong to the SINGLE
    # logical game, never the multi-game package table.
    for r in source_rows:
        try:
            logical_count = int(r.count)
        except (TypeError, ValueError):
            logical_count = 0
        if logical_count > 1:
            continue  # Handled as an explicit collection below.
        is_singleton_label = bool(r.group and len(indexed[_norm(r.group)]) == 1 and _norm(r.group) != _norm(r.title))
        normalized = normalize_display_title(r.title, r.platform)
        if not is_singleton_label and normalized == r.title:
            continue
        if not r.title or not r.platform:
            # Invalid/missing game title or platform belongs to source review.
            continue
        standalone.append(StandaloneRelease(
            r.source_row, r.title, normalized, r.platform,
            r.group if is_singleton_label else '',
            'Single logical game; release/store naming is metadata, not a package.'
        ))

    # A multigame package can have an empty column I. In that case the
    # explicitly delimited covered-games list in C + the count in D is the
    # authoritative membership statement.
    for r in source_rows:
        try:
            count = int(r.count)
        except (TypeError, ValueError):
            count = 0
        if count <= 1:
            continue
        titles = _members_from_covered(r.covered, count)
        valid = bool(titles and r.platform)
        reason = ('Column C lists all logical games and column D matches their count; each child inherits the package console.' if valid else
              'Column C cannot be split into the number of distinct games specified in D, or console is missing.')
        if not valid:
            conflicts.append(f'Row {r.source_row}: cannot resolve explicit covered games for {r.title}')
        proposals.append(PackageProposal(
            r.group or r.title, r.platform, 'explicit_column_c', (r.source_row,),
            tuple(PackageMember(t, r.platform, r.source_row, r.status) for t in titles),
            valid, 'shared_candidate' if valid else 'unknown', (reason,),
        ))
    return PackageReport(source, len(source_rows), tuple(sorted(
        proposals, key=lambda p: (p.source_rows[0], p.name.casefold(), p.evidence))),
        tuple(conflicts), tuple(sorted(standalone, key=lambda a: a.source_row)))


def analyze_csv(path: str | Path) -> PackageReport:
    return analyze_package_sources(parse_source_csv(path), source=str(path))


def analyze_prepared_import(plan) -> PackageReport:
    """Read existing importer plan without modifying mapping or import decisions.

    Uses original column header data from raw_cells, so the current mapper's
    missing alias for 'Underlying Master Games Covered' cannot discard column C.
    """
    headers = plan.headers
    missing = set(HEADINGS) - set(headers)
    if missing:
        raise ValueError(f'Missing required package headings: {sorted(missing)}')
    indices = {k: headers.index(k) for k in HEADINGS}
    parsed = []
    for r in plan.rows:
        cells = r.raw_cells
        parsed.append(SourceGame(r.source_row, *(
            _clean(cells[indices[k]]) if indices[k] < len(cells) else '' for k in HEADINGS)))
    return analyze_package_sources(parsed, source=plan.source_file)


def export_review_csv(report: PackageReport, path: str | Path) -> Path:
    """Save a new decision report; never write to the source spreadsheet."""
    dst = Path(path)
    with dst.open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['Package / Group','Console','Evidence','Source Rows',
                         'Logical Game','Source Row','Source Status','Auto Approve Membership?',
                         'Storage Relationship','Reason'])
        for proposal in report.proposals:
            members = proposal.members or (None,)
            for member in members:
                writer.writerow([proposal.name, proposal.platform, proposal.evidence,
                                 ', '.join(str(n) for n in proposal.source_rows),
                                 member.game_title if member else '',
                                 member.source_row if member else '',
                                 member.original_status if member else '',
                                 'Yes' if proposal.membership_auto_approvable else 'No',
                                 proposal.storage_relationship, ' '.join(proposal.reasons)])
    return dst


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description='Audit package associations without importing or deleting files')
    p.add_argument('csv_file')
    p.add_argument('--report-csv')
    p.add_argument('--summary-only', action='store_true')
    args = p.parse_args(argv)
    report = analyze_csv(args.csv_file)
    if args.report_csv:
        export_review_csv(report, args.report_csv)
    if args.summary_only:
        print(json.dumps({'summary': report.summary(), 'conflicts': report.conflicts}, indent=2))
    else:
        print(json.dumps(report.as_dict(), indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
