"""Tests for tracing an extracted BCAD file back to its archive without extracting it."""

from __future__ import annotations

import tempfile
import zipfile
import zlib
from pathlib import Path

from django.test import SimpleTestCase

from counties.brazos.source_validation import came_from_archive


class CameFromArchiveTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "INFO.TXT"
        self.archive = Path(tmp.name) / "export.zip"

    def _stage(self, extracted: bytes, members: dict[str, bytes]) -> bool:
        self.path.write_bytes(extracted)
        with zipfile.ZipFile(self.archive, "w") as zf:
            for name, content in members.items():
                zf.writestr(name, content)
        return came_from_archive(self.path, self.archive)

    def test_the_content_decides_and_the_name_does_not(self):
        self.assertTrue(self._stage(b"rows", {"export/2026-07-23_002022_INFO.TXT": b"rows"}))
        self.assertFalse(self._stage(b"rows", {"INFO.TXT": b"ROWS"}))
        self.assertFalse(self._stage(b"rows", {}))

    def test_a_file_of_another_size_with_the_same_checksum_does_not_match(self):
        same_checksum_as_an_empty_file = b"\x9d\x0a\xd9\x6d"
        self.assertEqual(zlib.crc32(same_checksum_as_an_empty_file), zlib.crc32(b""))

        self.assertFalse(self._stage(same_checksum_as_an_empty_file, {"INFO.TXT": b""}))

    def test_a_folder_in_the_archive_is_not_an_empty_file(self):
        self.assertFalse(self._stage(b"", {"export/": b""}))
        self.assertTrue(self._stage(b"", {"export/": b"", "export/INFO.TXT": b""}))

    def test_an_archive_that_cannot_be_read_holds_nothing(self):
        self.assertTrue(self._stage(b"rows", {"INFO.TXT": b"rows"}))
        data = bytearray(self.archive.read_bytes())
        # The zip version a reader needs, in the directory entry: later than any that exists.
        data[data.rindex(b"PK\x01\x02") + 6] = 200
        self.archive.write_bytes(data)
        with self.assertRaises(NotImplementedError):
            zipfile.ZipFile(self.archive)

        self.assertFalse(came_from_archive(self.path, self.archive))

        self.archive.unlink()
        self.assertFalse(came_from_archive(self.path, self.archive))
