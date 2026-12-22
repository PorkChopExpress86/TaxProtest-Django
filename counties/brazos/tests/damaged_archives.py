"""Write zips that ``zipfile`` cannot open, or cannot extract a member of (#263, #283)."""

from __future__ import annotations

import zipfile
from pathlib import Path


def write_corrupt_compressed_archive(archive: Path, member: str) -> None:
    """Write a zip whose member no longer decompresses.

    Damaging the start of the compressed data stops the decompressor itself. Damage
    elsewhere is usually found by the checksum, which raises ``BadZipFile`` instead.
    """
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, "some compressible text " * 50)
    data = bytearray(archive.read_bytes())
    start = 30 + len(member)  # The local header is 30 bytes, then the name.
    data[start : start + 8] = b"\xff" * 8
    archive.write_bytes(data)


def write_encrypted_archive(archive: Path, member: str) -> None:
    """Write a zip whose member is marked as encrypted, so reading it needs a password."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, "some text")
    data = bytearray(archive.read_bytes())
    # Bit 0 of the general-purpose flags, in the local header and the directory entry.
    data[6] |= 1
    data[data.rindex(b"PK\x01\x02") + 8] |= 1
    archive.write_bytes(data)


def write_unsupported_compression_archive(archive: Path, member: str) -> None:
    """Write a zip marked as DEFLATE64, which ``zipfile`` cannot decompress."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, "some text")
    data = bytearray(archive.read_bytes())
    # The compression method, in the local header and the directory entry.
    data[8] = 9
    data[data.rindex(b"PK\x01\x02") + 10] = 9
    archive.write_bytes(data)


def write_undecodable_name_archive(archive: Path, member: str, content: str) -> None:
    """Write a good zip whose directory gives its member a name that is not valid UTF-8."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, content)
    data = bytearray(archive.read_bytes())
    entry = data.rindex(b"PK\x01\x02")
    data[entry + 9] |= 0x08  # The flag that marks the name as UTF-8.
    data[entry + 46] = 0xFF  # The name starts 46 bytes in; no UTF-8 text holds this byte.
    archive.write_bytes(data)
