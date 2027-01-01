"""Small stdlib-only reader for BCAD's annual tax-rate xlsx workbooks."""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from lzma import LZMAError
from xml.etree import ElementTree as ET

from compression.zstd import ZstdError

#: What ``zipfile`` raises for a damaged or encrypted member. An encrypted one gives a
#: ``RuntimeError``, an unknown compression method its subclass ``NotImplementedError``, and a
#: wrong place in the zip's directory a ``ValueError``, an ``EOFError`` or, from 2**63 on, an
#: ``OverflowError``. Corrupt data gives the error of its compression method.
DAMAGED_MEMBER = (
    zipfile.BadZipFile,
    zlib.error,
    LZMAError,
    ZstdError,
    EOFError,
    OSError,
    OverflowError,
    RuntimeError,
    ValueError,
)

#: How many columns Excel's format allows. The last one is XFD.
MAX_COLUMNS = 16_384


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _column_index(reference: str) -> int:
    """The column of a cell, from 0. Raises ``ValueError`` after the last one that Excel allows.

    A row is read up to its last cell, so a wrong name could use up the memory (#738).
    """
    letters = re.match(r"[A-Za-z]+", reference or "")
    if not letters:
        return 0
    index = 0
    # A fourth letter is already too much, so a long name is not worked out.
    for char in letters.group(0).upper()[:4]:
        index = index * 26 + (ord(char) - ord("A") + 1)
    if index > MAX_COLUMNS:
        # Cut off, because the import stores this message.
        raise ValueError(
            f"Workbook worksheet has an unsupported column reference: {reference[:20]!r}"
        )
    return index - 1


def _read_xml(archive: zipfile.ZipFile, member: str, name: str) -> ET.Element:
    """The root of a member's XML. ``name`` is what an error calls the member.

    Raises ``KeyError`` when there is no such member, ``ET.ParseError`` when it is not valid XML,
    and ``ValueError`` when it cannot be read at all.
    """
    try:
        data = archive.read(member)
    except DAMAGED_MEMBER as exc:
        reason = str(exc) or type(exc).__name__
        raise ValueError(f"Workbook {name} cannot be read: {reason}") from exc
    try:
        return ET.fromstring(data)
    except (LookupError, ValueError) as exc:  # The XML names an encoding that is not supported.
        raise ValueError(f"Workbook {name} cannot be read: {exc}") from exc


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = _read_xml(archive, "xl/sharedStrings.xml", "shared strings")
    except KeyError:
        return []
    except ET.ParseError as exc:
        raise ValueError(f"Workbook shared strings cannot be read: {exc}") from exc
    strings: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        strings.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
    return strings


def _sheet_path(archive: zipfile.ZipFile, sheet_name: str | None) -> str:
    try:
        workbook = _read_xml(archive, "xl/workbook.xml", "member xl/workbook.xml")
        rels = _read_xml(archive, "xl/_rels/workbook.xml.rels", "member xl/_rels/workbook.xml.rels")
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
    except (zipfile.BadZipFile, NotImplementedError, ValueError) as exc:
        raise ValueError(f"Workbook is not a valid xlsx file: {exc}") from exc
    with archive:
        shared = _shared_strings(archive)
        path = _sheet_path(archive, sheet_name)
        try:
            sheet = _read_xml(archive, path, "worksheet")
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
