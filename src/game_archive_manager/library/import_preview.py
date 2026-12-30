"""Read-only preview of game checklist CSV and Excel (.xlsx) imports.

No writes, network calls, database connections, or background scans.
Uses only the Python standard library to inspect selected files.
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
import json
import posixpath
import re
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

SS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
MAX_XML_BYTES = 24 * 1024 * 1024  # Bounded inspection; not an arbitrary full-workbook importer.
MAX_INPUT_BYTES = 30 * 1024 * 1024
MAX_COLUMNS = 64
CELL_REFERENCE = re.compile(r"^([A-Z]{1,3})[0-9]+$", re.I)


@dataclass(frozen=True)
class ImportPreview:
    source_file: str
    source_type: str
    sheet: str
    header_row: int
    columns: dict[str, str | None]
    data_rows: int
    reported_completed: int
    reported_pending: int
    ambiguous_status_rows: int
    sample_rows: list[dict[str, str]]
    warnings: list[str]

    def as_dict(self):
        return asdict(self)


def _column_index(reference: str) -> int:
    match = CELL_REFERENCE.match(reference)
    if match is None:
        raise ValueError(f"Invalid Excel cell reference: {reference}")
    column = 0
    for character in match.group(1).upper():
        column = column * 26 + ord(character) - ord("A") + 1
    return column - 1


def _bounded_read(archive: ZipFile, member: str) -> bytes:
    try:
        info = archive.getinfo(member)
    except KeyError as error:
        raise ValueError(f"Excel file is missing {member}") from error
    if info.file_size > MAX_XML_BYTES:
        raise ValueError(f"Worksheet component exceeds {MAX_XML_BYTES} bytes")
    with archive.open(info) as source:
        content = source.read(MAX_XML_BYTES + 1)
    if len(content) > MAX_XML_BYTES:
        raise ValueError("Worksheet component exceeds inspection size limit")
    return content


def _shared_strings(archive: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = ET.fromstring(_bounded_read(archive, "xl/sharedStrings.xml"))
    return ["".join((t.text or "") for t in item.iter(f"{{{SS}}}t"))
            for item in root.iter(f"{{{SS}}}si")]


def _sheet_names_and_files(archive: ZipFile) -> list[tuple[str, str]]:
    book = ET.fromstring(_bounded_read(archive, "xl/workbook.xml"))
    relationships = ET.fromstring(_bounded_read(archive, "xl/_rels/workbook.xml.rels"))
    targets = {}
    for relation in relationships.iter(f"{{{PKG_REL}}}Relationship"):
        if relation.get("TargetMode") == "External":
            continue
        target = relation.get("Target", "")
        if target.startswith("/"):
            member = target.lstrip("/")
        else:
            member = posixpath.normpath(posixpath.join("xl", target))
        if not member.startswith("xl/") or ".." in PurePosixPath(member).parts:
            raise ValueError("Unsafe worksheet relationship in Excel file")
        targets[relation.get("Id")] = member
    result = []
    for sheet in book.iter(f"{{{SS}}}sheet"):
        relationship_id = sheet.get(f"{{{DOC_REL}}}id")
        if relationship_id in targets:
            member = targets[relationship_id]
            if member in archive.namelist() and member.startswith("xl/worksheets/"):
                result.append((sheet.get("name", "Unnamed"), member))
    if not result:
        raise ValueError("No readable worksheets found")
    return result


def _rows_from_sheet(archive: ZipFile, member: str, strings: list[str]):
    root = ET.fromstring(_bounded_read(archive, member))
    rows = []
    for row in root.iter(f"{{{SS}}}row"):
        try:
            row_number = int(row.get("r", "0"))
        except ValueError:
            continue
        if not (0 < row_number < 2_000_000):
            continue
        values = {}
        for cell in row.findall(f"{{{SS}}}c"):
            ref = cell.get("r", "")
            try:
                col = _column_index(ref)
            except ValueError:
                continue
            if col >= MAX_COLUMNS:
                continue
            value_type = cell.get("t")
            if value_type == "inlineStr":
                value = "".join((t.text or "") for t in cell.iter(f"{{{SS}}}t"))
            else:
                raw = cell.find(f"{{{SS}}}v")
                value = "" if raw is None or raw.text is None else raw.text
                if value_type == "s" and value:
                    try:
                        value = strings[int(value)]
                    except (IndexError, ValueError) as error:
                        raise ValueError("Invalid shared-string reference") from error
            values[col] = value.strip()
        rows.append((row_number, values))
    return rows


def _normalize(text: str) -> str:
    return " ".join(text.lower().replace("?", "").replace("_", " ").split())


def _find_columns(values: dict[int, str]) -> dict[str, int | None]:
    result = {"status": None, "title_or_package": None, "platform": None,
              "size_confidence": None, "covered_games": None,
              "linked_record": None, "vimms_search": None}
    for index, raw in values.items():
        text = _normalize(raw)
        if not text:
            continue
        if result["status"] is None and text in (
            "downloaded / archived", "archived", "complete", "completed",
            "downloaded", "downloaded/archived",
        ):
            result["status"] = index
        if result["title_or_package"] is None and (
            "game title" in text or text in ("download package / title",)
            or "archive package / game title" in text
        ):
            result["title_or_package"] = index
        if result["platform"] is None and text == "preferred platform":
            result["platform"] = index
        if result["size_confidence"] is None and text == "size confidence":
            result["size_confidence"] = index
        if result["covered_games"] is None and ("games covered" in text or "games(s) covered" in text or "master games" in text):
            result["covered_games"] = index
        if result["linked_record"] is None and text == "linked record":
            result["linked_record"] = index
        if result["vimms_search"] is None and (text == "vimm's search" or text == "vimms search"):
            result["vimms_search"] = index
    return result


def _inspect_rows(source_file: str, source_type: str, sheets: list[tuple[str, list[tuple[int, dict[int, str]]]]]) -> ImportPreview:
    candidates = []
    for sheet_name, rows in sheets:
        for row_number, values in rows[:20]:
            columns = _find_columns(values)
            if columns["status"] is not None and columns["title_or_package"] is not None:
                # Prefer explicitly named checklist tabs; never silently use a dashboard.
                priority = (10 if "checklist" in sheet_name.casefold() else 0)
                priority += int(columns["platform"] is not None)
                candidates.append((priority, sheet_name, row_number, values, columns, rows))
                break
    if not candidates:
        raise ValueError("No game checklist header found; manual column mapping required")
    _, sheet_name, header_num, headers, mapping, rows = max(candidates, key=lambda row: row[0])
    counts = {"yes": 0, "no": 0, "other": 0}
    sample = []
    row_total = 0
    for row_number, values in rows:
        if row_number <= header_num:
            continue
        title = values.get(mapping["title_or_package"], "").strip()
        if not title:
            continue
        status = values.get(mapping["status"], "").strip()
        normalized = status.casefold()
        if normalized in ("yes", "true", "complete", "completed", "verified", "1"):
            counts["yes"] += 1
        elif normalized in ("no", "false", "pending", "0", "not started"):
            counts["no"] += 1
        else:
            counts["other"] += 1
        row_total += 1
        if len(sample) < 3:
            sample.append({"row": str(row_number), "title_or_package": title,
                           "status": status,
                           "platform": values.get(mapping["platform"], "") if mapping["platform"] is not None else ""})
    warnings = []
    if mapping["platform"] is None:
        warnings.append("No Preferred Platform column: require explicit platform mapping before import.")
    if mapping["covered_games"] is not None:
        warnings.append("Package/compilation sheet: one row may cover multiple logical games. Review mapping before import.")
    if counts["other"]:
        warnings.append(f"{counts['other']} rows have blank or unrecognized archive status; do not auto-mark them Verified.")
    if mapping["size_confidence"] is not None:
        warnings.append("Size Confidence is storage-source quality, NOT archive verification status.")
    return ImportPreview(
        source_file=source_file, source_type=source_type, sheet=sheet_name,
        header_row=header_num,
        columns={name: headers.get(col, "") if col is not None else None for name, col in mapping.items()},
        data_rows=row_total, reported_completed=counts["yes"],
        reported_pending=counts["no"], ambiguous_status_rows=counts["other"],
        sample_rows=sample, warnings=warnings,
    )


def preview_file(path: str | Path) -> ImportPreview:
    """Inspect one explicitly provided CSV or XLSX file, without modifying it."""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(source)
    if source.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("File is too large for this read-only preview")
    suffix = source.suffix.lower()
    if suffix == ".csv":
        with source.open("r", encoding="utf-8-sig", newline="") as file:
            csv_rows = list(csv.reader(file))
        rows = [(index, {i: value.strip() for i, value in enumerate(values)})
                for index, values in enumerate(csv_rows, 1)]
        return _inspect_rows(str(source), "csv", [(source.stem, rows)])
    if suffix == ".xlsx":
        try:
            with ZipFile(source) as archive:
                strings = _shared_strings(archive)
                sheets = [(name, _rows_from_sheet(archive, member, strings))
                          for name, member in _sheet_names_and_files(archive)
                          if "checklist" in name.casefold()]
                if not sheets:
                    sheets = [(name, _rows_from_sheet(archive, member, strings))
                              for name, member in _sheet_names_and_files(archive)]
        except (BadZipFile, ET.ParseError) as error:
            raise ValueError("Invalid or damaged Excel file") from error
        return _inspect_rows(str(source), "xlsx", sheets)
    raise ValueError("Only .csv and .xlsx files are supported in this preview module")


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print('Usage: python -m game_archive_manager.library.import_preview "path-to-file.xlsx"')
        return 2
    try:
        print(json.dumps(preview_file(arguments[0]).as_dict(), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        print(f"Preview failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
