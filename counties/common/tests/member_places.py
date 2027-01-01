"""Write zips whose directory gives a member a wrong place, and good ones with unusual places."""

from __future__ import annotations

import struct
import zipfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

MEMBERS = {"first.txt": b"first rows", "nested/second.txt": b"second rows"}
#: What each county's reader says of a member that starts where none can.
MISPLACED = "some of its bytes are missing or wrong"


def write_zip(archive: Path) -> Path:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
        for name, data in MEMBERS.items():
            contents.writestr(name, data)
    return archive


def place_member_at(archive: Path, member: str, offset: int) -> None:
    """Make the zip's directory say, in a zip64 field, that this member starts at ``offset``."""
    data = bytearray(archive.read_bytes())
    entry = data.rindex(member.encode()) - 46  # The name follows the 46 bytes of the entry.
    if data[entry : entry + 4] != b"PK\x01\x02":
        raise ValueError(f"No directory entry for {member} in {archive}")
    field = struct.pack("<HHQ", 1, 8, offset)
    end = data.rindex(b"PK\x05\x06")
    # The length of the entry's extra fields, and that of the whole directory.
    for form, place in (("<H", entry + 30), ("<L", end + 12)):
        [length] = struct.unpack_from(form, data, place)
        struct.pack_into(form, data, place, length + len(field))
    data[entry + 42 : entry + 46] = b"\xff" * 4  # The offset is in the zip64 field.
    after_name = entry + 46 + len(member.encode())
    data[after_name:after_name] = field
    archive.write_bytes(data)


def misplaced_archives(folder: Path) -> Iterator[Path]:
    """Zips with a member that starts before the file, where the directory does, or past a seek."""
    with zipfile.ZipFile(write_zip(folder / "good.zip")) as contents:
        directory = contents.start_dir
    for offset in (directory, 2**63, 2**64 - 1):
        archive = write_zip(folder / f"misplaced-{offset}.zip")
        place_member_at(archive, list(MEMBERS)[-1], offset)
        yield archive
    # ``zipfile`` counts from the end of a zip, so bytes that its start lacks move each member.
    archive = write_zip(folder / "misplaced-before.zip")
    archive.write_bytes(archive.read_bytes()[20:])
    yield archive


def good_archives(folder: Path) -> Iterator[Path]:
    """Zips with and without zip64 fields, and with and without data before the first member."""
    for limit in (zipfile.ZIP64_LIMIT, 1):
        for before in (b"", b"what another program put there " * 50):
            with patch("zipfile.ZIP64_LIMIT", limit):
                archive = write_zip(folder / f"good-{limit}-{len(before)}.zip")
            data = archive.read_bytes()
            # A zip64 zip has an end record of its own, and a field with both sizes and the place.
            assert (b"PK\x06\x06" in data, b"\x01\x00\x18\x00" in data) == (limit == 1,) * 2
            archive.write_bytes(before + data)
            yield archive
