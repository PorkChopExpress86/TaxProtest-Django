"""Damage one member of a good zip in place, keeping its real name and the other members.

Except with a garbled name, the archive still opens and only reading the damaged member fails.
``add_nameless_file`` damages no member: it adds one that cannot be extracted.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from counties.common.tests.member_places import place_member_at

_CENTRAL_ENTRY = b"PK\x01\x02"
_CENTRAL_NAME_OFFSET = 46
_LOCAL_HEADER_SIZE = 30


def corrupt_member(archive: Path, member: str) -> None:
    """Make a deflated member undecompressable, which ``zipfile`` reports as ``zlib.error``."""
    data, local, _central = _locate(archive, member)
    name_length = int.from_bytes(data[local + 26 : local + 28], "little")
    extra_length = int.from_bytes(data[local + 28 : local + 30], "little")
    start = local + _LOCAL_HEADER_SIZE + name_length + extra_length
    data[start : start + 8] = b"\xff" * 8
    archive.write_bytes(data)


def corrupt_member_part_way(archive: Path, member: str) -> None:
    """Make a large deflated member undecompressable only after most of it has been read."""
    with zipfile.ZipFile(archive) as contents:
        size = contents.getinfo(member).compress_size
    data, local, _central = _locate(archive, member)
    start = local + size * 4 // 5
    data[start : start + 4096] = b"\xff" * 4096
    archive.write_bytes(data)


def break_checksum(archive: Path, member: str) -> None:
    """Record a wrong checksum for a member, which ``zipfile`` reports as ``BadZipFile``."""
    data, _local, central = _locate(archive, member)
    data[central + 16] ^= 0xFF
    archive.write_bytes(data)


def encrypt_member(archive: Path, member: str) -> None:
    """Mark a member as encrypted, so reading it without a password is a ``RuntimeError``."""
    data, local, central = _locate(archive, member)
    data[local + 6] |= 1
    data[central + 8] |= 1
    archive.write_bytes(data)


def use_unsupported_compression(archive: Path, member: str) -> None:
    """Mark a member as DEFLATE64, which ``zipfile`` refuses with ``NotImplementedError``."""
    data, local, central = _locate(archive, member)
    data[local + 8] = 9
    data[central + 10] = 9
    archive.write_bytes(data)


def recompress_and_corrupt(archive: Path, member: str) -> None:
    """Rewrite the zip with LZMA and damage the member's stream, which is an ``LZMAError``."""
    with zipfile.ZipFile(archive) as contents:
        members = {info.filename: contents.read(info) for info in contents.infolist()}
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_LZMA) as contents:
        for name, content in members.items():
            contents.writestr(name, content)
    data, local, _central = _locate(archive, member)
    start = local + _LOCAL_HEADER_SIZE + len(member.encode()) + 9  # past the LZMA header
    data[start : start + 8] = b"\xff" * 8
    archive.write_bytes(data)


def mislabel_as_zstandard(archive: Path, member: str) -> None:
    """Mark a deflated member as Zstandard, so decompressing it is a ``ZstdError``."""
    data, local, central = _locate(archive, member)
    data[local + 8] = 93
    data[central + 10] = 93
    archive.write_bytes(data)


def garble_member_name(archive: Path, member: str) -> None:
    """Give a member a name marked as UTF-8 that does not decode, a ``UnicodeDecodeError``."""
    data, _local, central = _locate(archive, member)
    data[central + 9] |= 0x08
    data[central + _CENTRAL_NAME_OFFSET] = 0xFF
    archive.write_bytes(data)


def misplace_member(archive: Path, member: str) -> None:
    """Record that a member starts at 2**63, where seeking in a file is a bare ``ValueError``."""
    place_member_at(archive, member, 2**63)


def add_nameless_file(archive: Path, name: str = "..") -> None:
    """Add a file whose name ``zipfile`` reads as empty, so extracting it is a ``ValueError``."""
    with zipfile.ZipFile(archive, "a") as contents:
        contents.writestr(name, "nameless")


def _locate(archive: Path, member: str) -> tuple[bytearray, int, int]:
    """Return the archive's bytes and where the member's local header and directory entry start."""
    with zipfile.ZipFile(archive) as contents:
        local = contents.getinfo(member).header_offset
        directory = contents.start_dir
    data = bytearray(archive.read_bytes())
    central = data.index(member.encode(), directory) - _CENTRAL_NAME_OFFSET
    if data[central : central + 4] != _CENTRAL_ENTRY:
        raise ValueError(f"No directory entry for {member} in {archive}")
    return data, local, central
