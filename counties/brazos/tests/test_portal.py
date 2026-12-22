"""Tests for the shared BCAD portal download helper."""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import requests
from django.core.management import CommandError
from django.test import SimpleTestCase

from counties.brazos.portal import download_archive, extract_zip
from counties.brazos.tests.damaged_archives import (
    write_corrupt_compressed_archive,
    write_encrypted_archive,
    write_unsupported_compression_archive,
)

FULL_ARCHIVE = b"complete archive bytes"


class FakeStream:
    def __init__(self, chunks: list[bytes], *, broken: bool = False):
        self.chunks = chunks
        self.broken = broken

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        yield from self.chunks
        if self.broken:
            raise requests.exceptions.ChunkedEncodingError("connection broken")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class DownloadArchiveTests(SimpleTestCase):
    def assert_failed_download_leaves_nothing_and_next_run_completes(self, failing: FakeStream):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "archives" / "certified_2024.zip"
            complete = FakeStream([FULL_ARCHIVE[:9], FULL_ARCHIVE[9:]])

            with patch("counties.brazos.portal.requests.get", side_effect=[failing, complete]):
                with self.assertRaises(CommandError):
                    download_archive(
                        "https://example.test/a.zip",
                        destination,
                        force=False,
                        dry_run=False,
                        log=lambda _: None,
                    )
                self.assertEqual(sorted(destination.parent.iterdir()), [])

                result = download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )

            self.assertEqual(result, destination)
            self.assertEqual(destination.read_bytes(), FULL_ARCHIVE)
            self.assertEqual(sorted(destination.parent.iterdir()), [destination])

    def test_interrupted_stream_leaves_nothing_and_next_run_downloads_again(self):
        self.assert_failed_download_leaves_nothing_and_next_run_completes(
            FakeStream([FULL_ARCHIVE[:9]], broken=True)
        )

    def test_rejects_non_http_url_scheme(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "certified.zip"
            with self.assertRaises(CommandError):
                download_archive(
                    "file:///etc/passwd",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )

    def test_zero_byte_cached_file_is_redownloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "certified.zip"
            destination.write_bytes(b"")
            with patch(
                "counties.brazos.portal.requests.get",
                return_value=FakeStream([FULL_ARCHIVE]),
            ) as mock_get:
                result = download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )

            self.assertEqual(result, destination)
            self.assertEqual(destination.read_bytes(), FULL_ARCHIVE)
            mock_get.assert_called_once()

    def test_non_empty_cache_hit_skips_download_unless_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "certified.zip"
            destination.write_bytes(b"cached")
            with patch("counties.brazos.portal.requests.get") as mock_get:
                download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )
            mock_get.assert_not_called()

            with patch(
                "counties.brazos.portal.requests.get",
                return_value=FakeStream([FULL_ARCHIVE]),
            ) as mock_get:
                download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=True,
                    dry_run=False,
                    log=lambda _: None,
                )
            mock_get.assert_called_once()
            self.assertEqual(destination.read_bytes(), FULL_ARCHIVE)

    def test_dry_run_skips_network_request_and_file_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "certified.zip"
            with patch("counties.brazos.portal.requests.get") as mock_get:
                download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=True,
                    log=lambda _: None,
                )
            mock_get.assert_not_called()
            self.assertFalse(destination.exists())


class ExtractZipTests(SimpleTestCase):
    def test_extracts_valid_zip_and_supports_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "ok.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("nested/data.txt", "hello")

            extract_dir = root / "out"
            extract_zip(archive, extract_dir, dry_run=True, log=lambda _: None)
            self.assertFalse((extract_dir / "nested" / "data.txt").exists())

            extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)
            self.assertEqual((extract_dir / "nested" / "data.txt").read_text(), "hello")

    def test_missing_or_corrupt_zip_raises_command_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(CommandError):
                extract_zip(root / "missing.zip", root / "out", dry_run=False, log=lambda _: None)

            corrupt = root / "corrupt.zip"
            corrupt.write_bytes(b"not-a-zip")
            with self.assertRaises(CommandError):
                extract_zip(corrupt, root / "out", dry_run=False, log=lambda _: None)

    def test_corrupt_compressed_data_raises_command_error_naming_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "corrupt.zip"
            write_corrupt_compressed_archive(archive, "data.txt")

            with self.assertRaises(CommandError) as ctx:
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertIn(str(archive), str(ctx.exception))

    def test_encrypted_archive_raises_command_error_naming_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "encrypted.zip"
            write_encrypted_archive(archive, "data.txt")

            with self.assertRaises(CommandError) as ctx:
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertIn(str(archive), str(ctx.exception))

    def test_unsupported_compression_raises_not_implemented_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "deflate64.zip"
            write_unsupported_compression_archive(archive, "data.txt")

            with self.assertRaises(NotImplementedError):
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

    def test_zip_slip_traversal_raises_command_error_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "evil.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../evil.txt", "pwned")

            extract_dir = root / "out"
            with self.assertRaises(CommandError):
                extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)
            self.assertFalse((root / "evil.txt").exists())
