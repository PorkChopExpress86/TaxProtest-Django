"""Small stdlib-only reader for BCAD's annual tax-rate xlsx workbooks."""

from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree as ET


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _column_index(reference: str) -> int:
    letters = re.match(r"[A-Za-z]+", reference or "")
    if not letters:
        return 0
    index = 0
    for char in letters.group(0).upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index - 1


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        data = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(data)
    strings: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        strings.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
    return strings


def _sheet_path(archive: zipfile.ZipFile, sheet_name: str | None) -> str:
    try:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    except (KeyError, ET.ParseError):
        if sheet_name and sheet_name != "Entities":
            raise ValueError(f"Workbook has no {sheet_name} sheet") from None
        return "xl/worksheets/sheet1.xml"
    rel_map = {
        rel.attrib.get("Id", ""): rel.attrib.get("Target", "")
        for rel in rels
        if _local(rel.tag) == "Relationship"
    }
    found = False
    for sheet in workbook.iter():
        if _local(sheet.tag) != "sheet":
            continue
        name = sheet.attrib.get("name", "")
        if sheet_name is not None and name != sheet_name:
            continue
        found = True
        rel_id = next(
            (value for key, value in sheet.attrib.items() if _local(key) == "id"),
            "",
        )
        target = rel_map.get(rel_id, "")
        if target:
            if target.startswith("/"):
                return target.lstrip("/")
            return f"xl/{target.lstrip('/')}"
    if sheet_name is not None and not found:
        raise ValueError(f"Workbook has no {sheet_name} sheet") from None
    return "xl/worksheets/sheet1.xml"


def read_xlsx_rows(data: bytes, *, sheet_name: str | None = "Entities") -> list[list[object]]:
    """Read one worksheet (default ``Entities``) into rows of cell values."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Workbook is not a valid xlsx file: {exc}") from exc
    with archive:
        shared = _shared_strings(archive)
        path = _sheet_path(archive, sheet_name)
        try:
            sheet = ET.fromstring(archive.read(path))
        except (KeyError, ET.ParseError) as exc:
            raise ValueError(f"Workbook worksheet cannot be read: {exc}") from exc
    rows: list[list[object]] = []
    for row in sheet.iter():
        if _local(row.tag) != "row":
            continue
        cells: dict[int, object] = {}
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            index = _column_index(cell.attrib.get("r", ""))
            kind = cell.attrib.get("t", "")
            value: object = None
            if kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter() if _local(t.tag) == "t")
            else:
                raw = next(
                    (child.text or "" for child in cell if _local(child.tag) == "v"),
                    "",
                )
                if kind == "s":
                    try:
                        value = shared[int(raw)]
                    except (ValueError, IndexError):
                        value = ""
                else:
                    value = raw
            cells[index] = value
        if not cells:
            rows.append([])
            continue
        width = max(cells) + 1
        rows.append([cells.get(i) for i in range(width)])
    return rows
