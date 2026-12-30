"""Read-only, independent CSV and XLSX export of the Master Library.

Exports a consistent SQLite snapshot; does not check whether archived game files
are online or modify the DB. CSV has one row per *version* so none are lost.
The Excel workbook adds one-logical-game summary and lossless detail sheets.

No third-party Excel writer is required: XLSX is written as standard OOXML.
The importer currently requires explicit approval on re-import; these exports
are not an automatic database restore mechanism.
"""

from __future__ import annotations

import csv
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

XML_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
XML_SPACE = "http://www.w3.org/XML/1998/namespace"
BAD_XML = re.compile("[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]")
MAX_EXCEL_ROWS = 1_048_576

VERSION_HEADERS = (
    "Downloaded / Archived", "Game Title", "Preferred Platform", "Game ID",
    "Version ID", "Edition", "Is Preferred", "Verification Origin",
    "File Path", "Actual Size (bytes)", "Actual Size (GB)", "SHA-256",
    "Hash Matched", "Verified At", "Archived At", "Physical Copies",
    "Physical Owners", "Linked Record", "Vimm's Search", "Size Confidence",
    "Source File", "Source Worksheet", "Source Row",
)
GAME_HEADERS = (
    "Downloaded / Archived", "Game Title", "Preferred Platform", "Game ID",
    "Preferred Version ID", "Console Versions", "Verified Versions",
    "Physical Copies", "Verification Origin", "File Path",
    "Actual Size (bytes)", "Actual Size (GB)", "SHA-256",
    "Verified At", "Archived At", "Linked Record", "Vimm's Search",
    "Size Confidence",
)
PHYSICAL_HEADERS = ("Game ID", "Version ID", "Game Title", "Platform", "Edition", "Owner", "Quantity")
AUDIT_HEADERS = ("Game ID", "Version ID", "Game Title", "Platform", "Event ID", "Origin",
                 "Recorded At", "File Path", "Size (bytes)", "SHA-256", "Hash Matched")
IMPORT_HEADERS = ("Game ID", "Version ID", "Game Title", "Platform", "Imported At", "Source File",
                  "Source Worksheet", "Source Row", "Action", "Original Archive Status",
                  "Archival Intent", "Linked Record", "Vimm's Search", "Size Confidence",
                  "Covered Games", "Covered Count", "Archive Package", "Raw Cells JSON", "Source SHA-256",
                  "Original Game ID", "Current Game ID", "Current Game Title",
                  "Original Title Snapshot", "Original Platform Snapshot")


@dataclass(frozen=True)
class ExportResult:
    file_path: str
    file_type: str
    logical_games: int
    console_versions: int
    physical_owner_entries: int
    verification_events: int
    source_provenance_rows: int


@dataclass(frozen=True)
class _Snapshot:
    games: list[dict]
    versions: list[dict]
    physical: list[dict]
    audit: list[dict]
    imports: list[dict]


def _read_snapshot(database_path) -> _Snapshot:
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("The library database must be a file.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")  # one consistent read transaction
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RuntimeError("Master Library schema v1 is required for this exporter.")
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"games", "game_versions"}.issubset(tables):
            raise RuntimeError("Master Library tables are missing.")

        def checked(table: str, required: set[str]):
            if table not in tables:
                return False
            present = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if not required.issubset(present):
                raise RuntimeError(f"Library table {table} has incompatible columns.")
            return True

        checked("games", {"id", "title"})
        checked("game_versions", {"id", "game_id", "platform", "edition", "is_preferred"})
        physical_exists = checked("physical_copies", {"version_id", "owner", "quantity"})
        digital_exists = checked("digital_records", {"version_id", "origin", "file_path", "size_bytes", "sha256", "verified_at", "archived_at", "hash_matched"})
        audit_exists = checked("digital_events", {"event_id", "version_id", "origin", "recorded_at", "file_path", "size_bytes", "sha256", "hash_matched"})
        imports_exists = checked("spreadsheet_import_rows", {"source_sha256", "worksheet", "source_row", "game_id", "version_id", "title_snapshot", "platform_snapshot", "action", "archival_intent", "original_status", "source_file", "linked_record", "vimms_search", "size_confidence", "covered_games", "covered_count", "archive_package", "raw_cells_json", "imported_at"})

        def rows(sql):
            return [dict(r) for r in db.execute(sql).fetchall()]

        games = rows("SELECT id, title FROM games ORDER BY title COLLATE NOCASE, id")
        versions = rows("""
            SELECT v.game_id, v.id AS version_id, g.title, v.platform, v.edition,
                   v.is_preferred
            FROM game_versions v JOIN games g ON g.id = v.game_id
            ORDER BY g.title COLLATE NOCASE, g.id, v.is_preferred DESC,
                     v.platform COLLATE NOCASE, v.id
        """)
        physical = rows("""
            SELECT p.version_id, v.game_id, g.title, v.platform, v.edition, p.owner, p.quantity
            FROM physical_copies p JOIN game_versions v ON v.id=p.version_id
            JOIN games g ON g.id=v.game_id
            ORDER BY g.title COLLATE NOCASE, v.game_id, v.platform COLLATE NOCASE,
                     p.owner COLLATE NOCASE
        """) if physical_exists else []
        digital = rows("""
            SELECT version_id, origin, file_path, size_bytes, sha256,
                   hash_matched, verified_at, archived_at FROM digital_records
        """) if digital_exists else []
        audit = rows("""
            SELECT d.event_id, d.version_id, v.game_id, g.title, v.platform,
                   d.origin, d.recorded_at, d.file_path, d.size_bytes,
                   d.sha256, d.hash_matched
            FROM digital_events d JOIN game_versions v ON v.id=d.version_id
            JOIN games g ON g.id=v.game_id
            ORDER BY d.event_id
        """) if audit_exists else []
        imports = rows("""
            SELECT i.game_id, i.version_id, g.title, v.platform, i.imported_at,
                   i.source_file, i.worksheet, i.source_row, i.action,
                   i.original_status, i.archival_intent, i.linked_record,
                   i.vimms_search, i.size_confidence, i.covered_games,
                   i.covered_count, i.archive_package, i.raw_cells_json,
                   i.source_sha256, v.game_id AS current_game_id,
                   current_game.title AS current_game_title,
                   i.title_snapshot, i.platform_snapshot
            FROM spreadsheet_import_rows i
            JOIN games g ON g.id=i.game_id JOIN game_versions v ON v.id=i.version_id
            JOIN games current_game ON current_game.id=v.game_id
            ORDER BY i.imported_at, i.source_file, i.worksheet, i.source_row
        """) if imports_exists else []
        db.rollback()

    by_digital = {r["version_id"]: r for r in digital}
    by_physical = {}
    for r in physical:
        by_physical.setdefault(r["version_id"], []).append(r)
    # Most recent source metadata wins for summary purposes, but all original
    # provenance records remain in their own workbook sheet.
    latest_import = {}
    for r in imports:
        key = r["version_id"]
        if key not in latest_import or (r["imported_at"], r["source_file"], r["source_row"]) >= (
                latest_import[key]["imported_at"], latest_import[key]["source_file"], latest_import[key]["source_row"]):
            latest_import[key] = r
    enriched = []
    for v in versions:
        item = dict(v)
        d = by_digital.get(v["version_id"], {})
        p = by_physical.get(v["version_id"], [])
        i = latest_import.get(v["version_id"], {})
        item.update({
            "verified": bool(d), "origin": d.get("origin"),
            "file_path": d.get("file_path"), "size_bytes": d.get("size_bytes"),
            "sha256": d.get("sha256"), "hash_matched": d.get("hash_matched"),
            "verified_at": d.get("verified_at"), "archived_at": d.get("archived_at"),
            "physical_copies": sum(entry["quantity"] for entry in p),
            "physical_owners": "; ".join(f'{entry["owner"]}: {entry["quantity"]}' for entry in p),
            "linked_record": i.get("linked_record"),
            "vimms_search": i.get("vimms_search"),
            "size_confidence": i.get("size_confidence"),
            "source_file": i.get("source_file"),
            "source_worksheet": i.get("worksheet"),
            "source_row": i.get("source_row"),
        })
        enriched.append(item)
    return _Snapshot(games, enriched, physical, audit, imports)


def _size_gb(size):
    return round(size / 1_000_000_000, 6) if size is not None else None


def _version_row(v):
    return ("Yes" if v["verified"] else "No", v["title"], v["platform"],
            v["game_id"], v["version_id"], v["edition"],
            "Yes" if v["is_preferred"] else "No",
            v["origin"].capitalize() if v["origin"] else None,
            v["file_path"], v["size_bytes"], _size_gb(v["size_bytes"]),
            v["sha256"], "Yes" if v["hash_matched"] == 1 else (
                "No" if v["hash_matched"] == 0 else None),
            v["verified_at"], v["archived_at"], v["physical_copies"],
            v["physical_owners"], v["linked_record"], v["vimms_search"],
            v["size_confidence"], v["source_file"], v["source_worksheet"],
            v["source_row"])


def _game_rows(snapshot):
    by_id = {}
    for v in snapshot.versions:
        by_id.setdefault(v["game_id"], []).append(v)
    result = []
    for g in snapshot.games:
        vs = by_id.get(g["id"], [])
        preferred = next((v for v in vs if v["is_preferred"]), None)
        d = preferred or {}
        result.append((
            "Yes" if d.get("verified") else "No", g["title"], d.get("platform"),
            g["id"], d.get("version_id"), len(vs),
            sum(bool(v["verified"]) for v in vs),
            sum(v["physical_copies"] for v in vs),
            d.get("origin", "").capitalize() if d.get("origin") else None,
            d.get("file_path"), d.get("size_bytes"), _size_gb(d.get("size_bytes")),
            d.get("sha256"), d.get("verified_at"), d.get("archived_at"),
            d.get("linked_record"), d.get("vimms_search"),
            d.get("size_confidence"),
        ))
    return result


def _physical_rows(snapshot):
    return [(r["game_id"], r["version_id"], r["title"], r["platform"],
             r["edition"], r["owner"], r["quantity"]) for r in snapshot.physical]


def _audit_rows(snapshot):
    return [(r["game_id"], r["version_id"], r["title"], r["platform"],
             r["event_id"], r["origin"], r["recorded_at"], r["file_path"],
             r["size_bytes"], r["sha256"], r["hash_matched"]) for r in snapshot.audit]


def _import_rows(snapshot):
    return [(r["game_id"], r["version_id"], r["title"], r["platform"],
             r["imported_at"], r["source_file"], r["worksheet"],
             r["source_row"], r["action"], r["original_status"],
             r["archival_intent"], r["linked_record"], r["vimms_search"],
             r["size_confidence"], r["covered_games"], r["covered_count"],
             r["archive_package"], r["raw_cells_json"], r["source_sha256"],
             r["game_id"], r["current_game_id"], r["current_game_title"],
             r["title_snapshot"], r["platform_snapshot"])
            for r in snapshot.imports]


def _csv_safe(value):
    """Prevent spreadsheet formula evaluation in exported CSV text cells."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _stage_file(destination: Path, writer, *, overwrite: bool):
    dest = destination.expanduser().resolve()
    if not dest.parent.is_dir():
        raise FileNotFoundError("Export destination folder does not exist.")
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Refusing to replace existing export: {dest}")
    temp = None
    try:
        with NamedTemporaryFile(dir=dest.parent, prefix=f".{dest.stem}_", suffix=".pending",
                                delete=False) as file:
            temp = Path(file.name)
            writer(file)
            file.flush()
            os.fsync(file.fileno())
        if overwrite:
            os.replace(temp, dest)
        elif os.name == "nt":
            # Windows rename cannot replace an existing file; unlike a hard
            # link, this also works on FAT/exFAT portable storage.
            os.rename(temp, dest)
        else:
            # Link creation is atomic and fails if the destination already
            # exists; avoids the check/replace race that could overwrite data.
            os.link(temp, dest)
            temp.unlink()
        return str(dest)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _cell_column(index):
    text = ""
    while index:
        index, digit = divmod(index - 1, 26)
        text = chr(65 + digit) + text
    return text


def _xml_sheet(headers, rows):
    if len(rows) + 1 > MAX_EXCEL_ROWS:
        raise ValueError("Excel row limit exceeded; export as CSV instead.")
    sheet = ET.Element(f"{{{XML_NS}}}worksheet")
    views = ET.SubElement(sheet, f"{{{XML_NS}}}sheetViews")
    view = ET.SubElement(views, f"{{{XML_NS}}}sheetView", {"workbookViewId": "0"})
    ET.SubElement(view, f"{{{XML_NS}}}pane", {"ySplit": "1", "topLeftCell": "A2", "activePane": "bottomLeft", "state": "frozen"})
    cols = ET.SubElement(sheet, f"{{{XML_NS}}}cols")
    for c, label in enumerate(headers, start=1):
        width = min(36, max(12, len(label) + 3))
        ET.SubElement(cols, f"{{{XML_NS}}}col", {"min": str(c), "max": str(c), "width": str(width), "customWidth": "1"})
    data = ET.SubElement(sheet, f"{{{XML_NS}}}sheetData")
    for row_idx, values in enumerate([headers, *rows], start=1):
        row = ET.SubElement(data, f"{{{XML_NS}}}row", {"r": str(row_idx)})
        for col_idx, value in enumerate(values, start=1):
            if value is None:
                continue
            attrs = {"r": f"{_cell_column(col_idx)}{row_idx}",
                     "s": "1" if row_idx == 1 else ("2" if row_idx % 2 else "0")}
            if type(value) in (int, float):
                cell = ET.SubElement(row, f"{{{XML_NS}}}c", {**attrs, "t": "n"})
                ET.SubElement(cell, f"{{{XML_NS}}}v").text = str(value)
            else:
                cell = ET.SubElement(row, f"{{{XML_NS}}}c", {**attrs, "t": "inlineStr"})
                istr = ET.SubElement(cell, f"{{{XML_NS}}}is")
                content = ET.SubElement(istr, f"{{{XML_NS}}}t", {f"{{{XML_SPACE}}}space": "preserve"})
                content.text = BAD_XML.sub("", str(value))
    ET.SubElement(sheet, f"{{{XML_NS}}}autoFilter", {"ref": f"A1:{_cell_column(len(headers))}{max(1, len(rows)+1)}"})
    return ET.tostring(sheet, encoding="utf-8", xml_declaration=True)


def _xlsx_bytes(sheets):
    # Build package with inline strings, styles and frozen/filterable headers.
    names = [name for name, _, _ in sheets]
    content = ET.Element("Types", {"xmlns": "http://schemas.openxmlformats.org/package/2006/content-types"})
    ET.SubElement(content, "Default", {"Extension": "rels", "ContentType": "application/vnd.openxmlformats-package.relationships+xml"})
    ET.SubElement(content, "Default", {"Extension": "xml", "ContentType": "application/xml"})
    ET.SubElement(content, "Override", {"PartName": "/xl/workbook.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"})
    ET.SubElement(content, "Override", {"PartName": "/xl/styles.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"})
    for i in range(len(names)):
        ET.SubElement(content, "Override", {"PartName": f"/xl/worksheets/sheet{i+1}.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"})
    rels = ET.Element("Relationships", {"xmlns": PACKAGE_REL})
    ET.SubElement(rels, "Relationship", {"Id": "rId1", "Type": OFFICE_REL + "/officeDocument", "Target": "xl/workbook.xml"})
    workbook = ET.Element(f"{{{XML_NS}}}workbook", {"xmlns:r": OFFICE_REL})
    wbviews = ET.SubElement(workbook, f"{{{XML_NS}}}bookViews")
    ET.SubElement(wbviews, f"{{{XML_NS}}}workbookView", {"activeTab": "0"})
    wbsheets = ET.SubElement(workbook, f"{{{XML_NS}}}sheets")
    wb_rels = ET.Element("Relationships", {"xmlns": PACKAGE_REL})
    for i, name in enumerate(names, start=1):
        ET.SubElement(wbsheets, f"{{{XML_NS}}}sheet", {"name": name, "sheetId": str(i), f"{{{OFFICE_REL}}}id": f"rId{i}"})
        ET.SubElement(wb_rels, "Relationship", {"Id": f"rId{i}", "Type": OFFICE_REL + "/worksheet", "Target": f"worksheets/sheet{i}.xml"})
    ET.SubElement(wb_rels, "Relationship", {"Id": f"rId{len(names)+1}", "Type": OFFICE_REL + "/styles", "Target": "styles.xml"})
    styles_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="{XML_NS}">
  <fonts count="2"><font><sz val="11"/><name val="Segoe UI"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Segoe UI"/></font></fonts>
  <fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF334A63"/><bgColor indexed="64"/></patternFill></fill></fills>
  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
</styleSheet>'''.encode("utf-8")
    def xml(value):
        return ET.tostring(value, encoding="utf-8", xml_declaration=True)
    import io
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED, compresslevel=6) as zipfile:
        zipfile.writestr("[Content_Types].xml", xml(content))
        zipfile.writestr("_rels/.rels", xml(rels))
        zipfile.writestr("xl/workbook.xml", xml(workbook))
        zipfile.writestr("xl/_rels/workbook.xml.rels", xml(wb_rels))
        zipfile.writestr("xl/styles.xml", styles_xml)
        for i, (_, headers, rows) in enumerate(sheets, start=1):
            zipfile.writestr(f"xl/worksheets/sheet{i}.xml", _xml_sheet(headers, rows))
    return buffer.getvalue()


def _result(snapshot: _Snapshot, path: str, type_: str) -> ExportResult:
    return ExportResult(path, type_, len(snapshot.games), len(snapshot.versions),
                        len(snapshot.physical), len(snapshot.audit), len(snapshot.imports))


def _write_csv_snapshot(snap, file):
    import io
    stream = io.TextIOWrapper(file, encoding="utf-8-sig", newline="", write_through=True)
    try:
        writer = csv.writer(stream)
        writer.writerow(VERSION_HEADERS)
        writer.writerows(tuple(_csv_safe(v) for v in _version_row(row)) for row in snap.versions)
        stream.flush()
    finally:
        stream.detach()


def _xlsx_snapshot_payload(snap):
    sheets = [
        ("Master Library", GAME_HEADERS, _game_rows(snap)),
        ("Console Versions", VERSION_HEADERS, [_version_row(v) for v in snap.versions]),
        ("Physical Copies", PHYSICAL_HEADERS, _physical_rows(snap)),
        ("Verification History", AUDIT_HEADERS, _audit_rows(snap)),
        ("Import Provenance", IMPORT_HEADERS, _import_rows(snap)),
    ]
    return _xlsx_bytes(sheets)


def export_csv(database_path, destination, *, overwrite=False) -> ExportResult:
    """Write a flat, one-row-per-console-version, UTF-8 BOM CSV.

    File creation is atomic on filesystems supporting hard links. Existing
    outputs are never replaced unless overwrite=True is explicitly passed.
    """
    target = Path(destination)
    if target.suffix.lower() != ".csv":
        raise ValueError("CSV export requires a .csv destination.")
    if type(overwrite) is not bool:
        raise TypeError("overwrite must be a bool")
    source = Path(database_path).expanduser().resolve(strict=True)
    if source == target.expanduser().resolve():
        raise ValueError("Cannot export over the Master Library database.")
    snap = _read_snapshot(database_path)
    return _result(snap, _stage_file(target, lambda file: _write_csv_snapshot(snap, file),
                                     overwrite=overwrite), "csv")


def export_xlsx(database_path, destination, *, overwrite=False) -> ExportResult:
    """Write a formatted five-sheet Excel workbook, without external packages."""
    target = Path(destination)
    if target.suffix.lower() != ".xlsx":
        raise ValueError("Excel export requires a .xlsx destination.")
    if type(overwrite) is not bool:
        raise TypeError("overwrite must be a bool")
    source = Path(database_path).expanduser().resolve(strict=True)
    if source == target.expanduser().resolve():
        raise ValueError("Cannot export over the Master Library database.")
    snap = _read_snapshot(database_path)
    payload = _xlsx_snapshot_payload(snap)
    return _result(snap, _stage_file(target, lambda file: file.write(payload), overwrite=overwrite), "xlsx")
