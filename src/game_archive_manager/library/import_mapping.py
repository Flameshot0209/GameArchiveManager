"""Read-only column mapping and import planning for CSV/XLSX game checklists.

This module never edits its input, any database, or game archives. A plan is
NOT authorization to create, merge, or mark games verified. Later transactional
import must recheck the source SHA-256 and require explicit match decisions.
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
import json
import posixpath
import re
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from typing import Mapping

from .import_preview import preview_file
from .import_intelligence_rules import import_status_intent
from .title_identity import logical_title, title_key
from .title_aliases import alias_matches, validate_alias_snapshot

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MAX_INPUT_BYTES = 30 * 1024 * 1024
MAX_XML_BYTES = 24 * 1024 * 1024
MAX_ROWS = 20_000
MAX_COLUMNS = 64
FIELDS = ("title_or_package", "status", "platform", "covered_games",
          "linked_record", "vimms_search", "size_confidence",
          "covered_count", "archive_package")

ALIASES = {
    "title_or_package": {"game title", "game titles", "game title(s)",
                         "archive package / game title", "download package / title",
                         "download package / game title", "archive package / title"},
    "status": {"downloaded / archived", "archived", "downloaded", "complete", "completed", "archive status"},
    "platform": {"preferred platform", "platform", "console"},
    "covered_games": {"master games covered", "master game(s) covered",
                      "games covered", "game(s) covered", "games(s) covered"},
    "covered_count": {"logical games covered", "number of games covered"},
    "archive_package": {"archive release / package", "archive package", "release package"},
    "linked_record": {"linked record"},
    "vimms_search": {"vimm's search", "vimms search"},
    "size_confidence": {"size confidence"},
}
YES = {"yes", "true", "complete", "completed", "verified", "1"}
NO = {"no", "false", "pending", "not started", "0"}
CELL_REF = re.compile(r"^([A-Z]{1,3})([0-9]+)$", re.I)


def _key(value: str) -> str:
    return " ".join(value.strip().casefold().replace("_", " ").replace("?", "").split())


def _column_number(ref: str) -> int | None:
    match = CELL_REF.fullmatch(ref)
    if match is None:
        return None
    number = 0
    for character in match.group(1).upper():
        number = number * 26 + ord(character) - ord("A") + 1
    return number - 1


def _xml(archive: ZipFile, member: str) -> ET.Element:
    try:
        info = archive.getinfo(member)
    except KeyError as err:
        raise ValueError(f"Missing Excel component: {member}") from err
    if info.file_size > MAX_XML_BYTES:
        raise ValueError("Excel component exceeds size limit")
    with archive.open(info) as inp:
        content = inp.read(MAX_XML_BYTES + 1)
    if len(content) > MAX_XML_BYTES:
        raise ValueError("Excel component exceeds size limit")
    try:
        return ET.fromstring(content)
    except ET.ParseError as err:
        raise ValueError("Malformed Excel XML") from err


def _xlsx_rows(path: Path) -> dict[str, list[tuple[int, tuple[str, ...]]]]:
    """Read bounded raw worksheets independently of the preview UI API."""
    result = {}
    try:
        with ZipFile(path) as archive:
            workbook = _xml(archive, "xl/workbook.xml")
            rels = _xml(archive, "xl/_rels/workbook.xml.rels")
            targets = {}
            for rel in rels.iter(f"{{{REL_NS}}}Relationship"):
                if rel.get("TargetMode") == "External":
                    continue
                target = rel.get("Target", "")
                member = (target.lstrip("/") if target.startswith("/") else
                          posixpath.normpath(posixpath.join("xl", target)))
                if (not member.startswith("xl/worksheets/") or
                        ".." in PurePosixPath(member).parts):
                    continue
                targets[rel.get("Id")] = member
            shared = []
            if "xl/sharedStrings.xml" in archive.namelist():
                root = _xml(archive, "xl/sharedStrings.xml")
                shared = ["".join((t.text or "") for t in item.iter(f"{{{NS}}}t"))
                          for item in root.iter(f"{{{NS}}}si")]
            for sheet in workbook.iter(f"{{{NS}}}sheet"):
                name = sheet.get("name", "")
                member = targets.get(sheet.get(f"{{{R_NS}}}id"))
                if member is None or member not in archive.namelist():
                    continue
                root = _xml(archive, member)
                rows = []
                for row in root.iter(f"{{{NS}}}row"):
                    try:
                        n = int(row.get("r", "0"))
                    except ValueError:
                        continue
                    if n < 1 or n > MAX_ROWS:
                        raise ValueError("Row number exceeds inspection limit")
                    cells = [""] * MAX_COLUMNS
                    for cell in row.findall(f"{{{NS}}}c"):
                        index = _column_number(cell.get("r", ""))
                        if index is None or index >= MAX_COLUMNS:
                            continue
                        typ = cell.get("t")
                        if typ == "inlineStr":
                            value = "".join((t.text or "") for t in cell.iter(f"{{{NS}}}t"))
                        else:
                            node = cell.find(f"{{{NS}}}v")
                            value = "" if node is None or node.text is None else node.text
                            if typ == "s" and value:
                                try:
                                    value = shared[int(value)]
                                except (IndexError, ValueError) as err:
                                    raise ValueError("Invalid shared string index") from err
                        cells[index] = value.strip()
                    rows.append((n, tuple(cells)))
                result[name] = rows
    except BadZipFile as err:
        raise ValueError("Invalid XLSX archive") from err
    if not result:
        raise ValueError("No readable worksheets")
    return result


def _source_rows(path: Path) -> dict[str, list[tuple[int, tuple[str, ...]]]]:
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("Source exceeds inspection size limit")
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            rows = []
            for n, record in enumerate(csv.reader(stream), 1):
                if n > MAX_ROWS or len(record) > MAX_COLUMNS:
                    raise ValueError("CSV exceeds inspection row/column limits")
                rows.append((n, tuple(s.strip() for s in record)))
        return {path.stem: rows}
    if path.suffix.lower() == ".xlsx":
        return _xlsx_rows(path)
    raise ValueError("Only CSV or XLSX files are supported")


def _resolve_columns(headers: tuple[str, ...], overrides: Mapping[str, str | int]) -> dict[str, int | None]:
    unknown = set(overrides) - set(FIELDS)
    if unknown:
        raise ValueError(f"Unknown field mappings: {', '.join(sorted(unknown))}")
    normalized = [_key(h) for h in headers]
    result = {}
    for field in FIELDS:
        specified = overrides.get(field)
        if specified is not None:
            if isinstance(specified, bool):
                raise ValueError("Column indices must be whole numbers, not booleans")
            if isinstance(specified, int):
                if specified < 0 or specified >= len(headers):
                    raise ValueError(f"Column index out of range for {field}")
                result[field] = specified
                continue
            if not isinstance(specified, str) or not specified.strip():
                raise ValueError(f"Invalid column mapping for {field}")
            candidates = [i for i, h in enumerate(normalized) if h == _key(specified)]
            if len(candidates) != 1:
                raise ValueError(f"Column heading is missing or duplicated for {field}: {specified}")
        else:
            candidates = [i for i, h in enumerate(normalized) if h in ALIASES[field]]
            if field == "title_or_package" and not candidates:
                candidates = [i for i, h in enumerate(normalized) if "game title" in h]
        if len(candidates) > 1:
            raise ValueError(f"Multiple possible columns for {field}; select one explicitly")
        result[field] = candidates[0] if candidates else None
    if result["title_or_package"] is None or result["status"] is None:
        raise ValueError("Game title and archive status columns must be mapped")
    used = [index for index in result.values() if index is not None]
    if len(used) != len(set(used)):
        raise ValueError("Different fields cannot use the same column")
    return result


@dataclass(frozen=True)
class PreparedGameRow:
    source_row: int
    title_or_package: str
    platform: str
    original_status: str
    archival_intent: str  # imported_verified / pending / review_status
    covered_games: str
    linked_record: str
    vimms_search: str
    size_confidence: str
    covered_count: str
    archive_package: str
    resolution: str  # proposed_new / requires_review / invalid
    candidate_game_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    raw_cells: tuple[str, ...]  # entire source row; never silently drop other fields


@dataclass(frozen=True)
class PreparedImport:
    source_file: str
    source_sha256: str
    worksheet: str
    header_row: int
    headers: tuple[str, ...]
    column_mapping: dict[str, int | None]
    platform_fallback: str | None
    rows: tuple[PreparedGameRow, ...]
    warnings: tuple[str, ...]

    def as_dict(self):
        return asdict(self)

    @property
    def requires_review(self) -> int:
        return sum(row.resolution != "proposed_new" for row in self.rows)


def prepare_import(
    path: str | Path,
    *,
    platform_fallback: str | None = None,
    sheet_name: str | None = None,
    header_row: int | None = None,
    column_overrides: Mapping[str, str | int] | None = None,
    existing_versions: tuple[Mapping[str, str], ...] | list[Mapping[str, str]] = (),
    existing_aliases: tuple[Mapping[str, str], ...] | list[Mapping[str, str]] = (),
) -> PreparedImport:
    """Prepare immutable proposals. NEVER writes a library or decides to merge.

    existing_versions is a snapshot supplied by the caller, not a live DB.
    Each version has game_id, title, platform; no automatic linking is done.
    Explicit platform_fallback is required for sheets without a platform column.
    """
    path = Path(path)
    if platform_fallback is not None and not platform_fallback.strip():
        raise ValueError("Platform fallback must not be blank")
    if header_row is not None and (type(header_row) is not int or header_row < 1):
        raise ValueError("Header row must be a positive whole number")
    source = _source_rows(path)
    if sheet_name is None or header_row is None:
        # preview_file is a stable public API of the completed preview module.
        preview = preview_file(path)
        if sheet_name is None:
            sheet_name = preview.sheet
        if header_row is None:
            header_row = preview.header_row
    if sheet_name not in source:
        raise ValueError(f"Worksheet not found: {sheet_name}")
    found = {number: cells for number, cells in source[sheet_name]}
    if header_row not in found:
        raise ValueError(f"Header row not found: {header_row}")
    headers = found[header_row]
    columns = _resolve_columns(headers, column_overrides or {})
    if columns["platform"] is None and not platform_fallback:
        raise ValueError("Missing platform column: explicitly choose a console before import")

    source_hash = sha256(path.read_bytes()).hexdigest()
    existing = []
    for item in existing_versions:
        if not all(isinstance(item.get(k), str) and item[k].strip()
                   for k in ("game_id", "title", "platform")):
            raise ValueError("Existing version snapshot must contain game_id, title, platform")
        existing.append(item)
    aliases = validate_alias_snapshot(existing_aliases, {item['game_id'] for item in existing})
    alias_consoles = {}
    for item in existing:
        alias_consoles.setdefault(item['game_id'], []).append(item['platform'])
    proposed = []
    observed = {}
    for number, cells in source[sheet_name]:
        if number <= header_row:
            continue
        def get(field: str) -> str:
            column = columns[field]
            return cells[column].strip() if column is not None and column < len(cells) else ""
        title = get("title_or_package")
        status = get("status")
        covered = get("covered_games")
        if not (title or status or covered):
            continue
        platform = get("platform") or (platform_fallback or "")
        warnings = []
        if not title:
            warnings.append("Missing game title: manual correction required")
        if not platform:
            warnings.append("Missing platform: manual correction required")
        state = _key(status)
        intent = import_status_intent(status)
        if intent == "review_status":
            warnings.append("Unknown or missing archive status: never assume Verified")
        covered_count = get("covered_count")
        archive_package = get("archive_package")
        if covered and _key(covered) != _key(title):
            warnings.append("Package lists different covered games: review individual logical-game mapping")
        if covered_count:
            try:
                if int(covered_count) > 1:
                    warnings.append("Multi-game package: review each logical game before import")
            except ValueError:
                warnings.append("Unrecognized logical game count: review package manually")
        # A different release label alone is normal (e.g. "Game (USA)").
        # Keep it visible in the plan; count/title indications flag compilations.
        # A semicolon without a following space can be part of a real title
        # (e.g. Steins;Gate). Keep "Game A; Game B" flagged as a list.
        if "; " in title or " | " in title:
            warnings.append("Possible multi-title source cell: never split or merge automatically")
        raw_title_key, platform_key = _key(title), _key(platform)
        logical_key = title_key(title, platform)
        if title and not logical_key:
            warnings.append("Missing logical game title after console qualifier: manual correction required")
        candidates = sorted({item["game_id"] for item in existing
                             if _key(item["title"]) == raw_title_key or
                             (logical_key and title_key(item["title"], item["platform"]) == logical_key)}) if title else []
        alias_candidates = {item['game_id'] for item in aliases
                            if alias_matches(item['source_title'], item['platform'], title, platform,
                                             alias_consoles.get(item['game_id'], ()))} if title else set()
        candidates = sorted(set(candidates) | alias_candidates)
        if alias_candidates:
            warnings.append('Source alias evidence requires explicit game/version selection; never auto-approve an alias')
        if candidates:
            exact = [item for item in existing if item["game_id"] in candidates and
                     _key(item["platform"]) == platform_key]
            warnings.append("Possible existing game: explicitly select matching game/version or create new")
            if len(exact) > 1 or len(candidates) > 1:
                warnings.append("More than one possible existing record; do not merge automatically")
        duplicate_key = (_key(logical_title(title, platform)), platform_key)
        if title and duplicate_key in observed:
            warnings.append(f"Duplicate title/platform in source (first at row {observed[duplicate_key]})")
        elif title:
            observed[duplicate_key] = number
        resolution = "requires_review" if warnings else "proposed_new"
        if not title or not platform:
            resolution = "invalid"
        proposed.append(PreparedGameRow(
            source_row=number, title_or_package=title, platform=platform,
            original_status=status, archival_intent=intent,
            covered_games=covered, linked_record=get("linked_record"),
            vimms_search=get("vimms_search"), size_confidence=get("size_confidence"),
            covered_count=covered_count, archive_package=archive_package,
            resolution=resolution, candidate_game_ids=tuple(candidates),
            warnings=tuple(warnings), raw_cells=cells,
        ))
    warnings = ["PREVIEW ONLY: no game records, verification status, or source files have been changed.",
                "Similar titles are never merged automatically; import requires an approval step."]
    if columns["platform"] is None:
        warnings.append("Explicit console fallback used; inspect every row before importing.")
    return PreparedImport(str(path), source_hash, sheet_name, header_row,
                          headers, columns, platform_fallback,
                          tuple(proposed), tuple(warnings))


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Preview spreadsheet mapping without modifying files")
    parser.add_argument("source_file")
    parser.add_argument("--platform", help="Explicit fallback for sheets without a platform column")
    parser.add_argument("--sheet", help="Worksheet name")
    parser.add_argument("--header-row", type=int)
    args = parser.parse_args(argv)
    try:
        plan = prepare_import(args.source_file, platform_fallback=args.platform,
                              sheet_name=args.sheet, header_row=args.header_row)
        print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as err:
        print(f"Import preparation failed: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
