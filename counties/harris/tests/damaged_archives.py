"""Damage one member of a good zip in place, keeping its real name and the other members.

The archive still opens and lists its members; only reading the damaged one fails.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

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
