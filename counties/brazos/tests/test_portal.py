"""Tests for the shared BCAD portal helpers: which links to use, downloads and extraction."""

from __future__ import annotations

import errno
import os
import random
import tempfile
import zipfile
from itertools import product
from pathlib import Path
from unittest.mock import patch

import requests
from django.core.management import CommandError
from django.test import SimpleTestCase

from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    GIS_PORTAL_URL,
    certified_export_links,
    download_archive,
    extract_zip,
    gis_archive_links,
    resolve_timestamped_file,
)
from counties.brazos.tests.damaged_archives import (
    add_member_without_a_name,
    cut_out_bytes,
    repack_as_deflate64,
    write_corrupt_compressed_archive,
    write_encrypted_archive,
)
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.common.import_source_digests import PART_SUFFIX

FULL_ARCHIVE = b"complete archive bytes"

#: Every method ``zipfile`` can decompress.
ZIP_METHODS = (
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
    zipfile.ZIP_ZSTANDARD,
)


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


class CertifiedExportLinksTests(SimpleTestCase):
    """What makes a link of the certified-data page a certified export, and of which year."""

    UPLOADS = "https://brazoscad.org/wp-content/uploads"

    def exports(self, *links: tuple[str, str]) -> dict[int | None, list[str]]:
        # The last link makes the page valid when a case expects no other export.
        links = (*links, ("Download 2016 Certified Data", "/2016.zip"))
        page = "".join(f'<a href="{address}">{text}</a>' for text, address in links)
        found = certified_export_links(page, BCAD_PORTAL_URL)
        self.assertEqual(found.pop(2016), ["https://brazoscad.org/2016.zip"])
        return found

    def test_the_text_or_the_file_name_must_say_certified(self):
        for text, name in (
            ("Download 2026 Certified Data", "2026.zip"),
            ("DOWNLOAD 2026 CERTIFIED DATA", "2026.ZIP"),
            ("2026", "2026-CERTIFED-APPRAISAL-EXPORT-1.zip"),
            ("2026", "2026-certification-export.zip"),
        ):
            with self.subTest(text, name=name):
                address = f"{self.UPLOADS}/2026/08/{name}"
                self.assertEqual(self.exports((text, address)), {2026: [address]})

    def test_another_link_is_not_an_export(self):
        for text, address in (
            ("2026 maps", f"{self.UPLOADS}/2026/08/2026-Maps.zip"),
            ("2026 maps", f"{self.UPLOADS}/certified/2026-Maps.zip"),
            # Its full address holds the word, because the page's own address does.
            ("2026 maps", "2026-Maps.zip"),
            ("2026 Certified Export Layout", f"{self.UPLOADS}/2026/08/2026.zip"),
            ("2026 CERTIFIED EXPORT LAYOUT", f"{self.UPLOADS}/2026/08/2026.zip"),
            ("2026 Certified Data", f"{self.UPLOADS}/2026/08/2026-Export-Layout.zip"),
            ("2026 Certified Data", f"{self.UPLOADS}/2026/08/2026-Certified-Data.pdf"),
        ):
            with self.subTest(text, address=address):
                self.assertEqual(self.exports((text, address)), {})

    def test_a_folder_named_layout_does_not_rule_an_export_out(self):
        address = f"{self.UPLOADS}/layouts/2026-Certified-Export.zip"

        self.assertEqual(self.exports(("2026", address)), {2026: [address]})

    def test_the_year_is_read_from_the_text_then_the_file_name_and_never_the_folder(self):
        for text, name, year in (
            ("Download 2022 Certified Data", "2023-export.zip", 2022),
            ("Certified Data", "Brazos-2022-Export.zip", 2022),
            ("Certified Data", "Brazos%202022%20Export.zip", 2022),
            ("Certified Data", "export.zip", None),
        ):
            with self.subTest(text, name=name):
                address = f"{self.UPLOADS}/2023/08/{name}"
                self.assertEqual(self.exports((text, address)), {year: [address]})

    def test_a_year_lists_each_of_its_addresses_once_in_page_order(self):
        first, second = f"{self.UPLOADS}/a.zip", f"{self.UPLOADS}/b.zip"

        found = self.exports(
            ("2026 Certified Data", first),
            ("2026 Certified Data", second),
            ("2026 Certified Data", "/wp-content/uploads/a.zip"),
        )

        self.assertEqual(found, {2026: [first, second]})


class WhitespaceAroundAnAddressTests(SimpleTestCase):
    """A browser ignores it, so the rules of both pages do too (#795)."""

    RULES = (
        (certified_export_links, BCAD_PORTAL_URL, "Download 2027 Certified Data"),
        (gis_archive_links, GIS_PORTAL_URL, "2027 Certified Shapefiles Download"),
    )
    #: As a page writes the address, and as it is absolute. ``urljoin`` leaves one of another
    #: scheme than the page's as it is.
    ADDRESSES = (
        ("/2027.zip", "https://brazoscad.org/2027.zip"),
        ("http://brazoscad.org/2027.zip", "http://brazoscad.org/2027.zip"),
    )

    @staticmethod
    def page(text: str, *hrefs: str) -> str:
        return "".join(f'<a href="{href}">{text}</a>' for href in hrefs)

    def test_it_is_left_out_of_the_address(self):
        """Also when the page lists the address without it too, which is one address then."""
        for (rule, page_url, text), (written, address), space in product(
            self.RULES, self.ADDRESSES, (" ", "\t", "\n")
        ):
            for spaced in (f"{space}{written}", f"{written}{space}", f"{space}{written}{space}"):
                for hrefs in ((spaced,), (written, spaced), (spaced, written)):
                    with self.subTest(rule.__name__, hrefs=hrefs):
                        found = rule(self.page(text, *hrefs), page_url)
                        self.assertEqual(found, {2027: [address]})

    def test_a_malformed_address_is_named_without_it(self):
        for rule, page_url, text in self.RULES:
            page = self.page(text, "/2027.zip", "http://[bad/2027.zip ")
            with self.subTest(rule.__name__), self.assertRaises(CommandError) as raised:
                rule(page, page_url)
            self.assertEqual(
                str(raised.exception),
                f'The address of the link "{text}" at {page_url} cannot be read: '
                "http://[bad/2027.zip (Invalid IPv6 URL)",
            )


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

                # A killed download leaves its unfinished file, which the next download replaces.
                destination.with_name(destination.name + PART_SUFFIX).write_bytes(b"unfinished")
                result = download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )

            self.assertEqual(result, "https://example.test/a.zip")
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

            self.assertEqual(result, "https://example.test/a.zip")
            self.assertEqual(destination.read_bytes(), FULL_ARCHIVE)
            mock_get.assert_called_once()

    def test_non_empty_cache_hit_skips_download_unless_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "certified.zip"
            destination.write_bytes(b"cached")
            site = FakeBcad()
            site.files["https://example.test/a.zip"] = b"served"
            with site.online():
                download_archive(
                    "https://example.test/a.zip",
                    destination,
                    force=False,
                    dry_run=False,
                    log=lambda _: None,
                )
            self.assertEqual(site.requests, [("HEAD", "https://example.test/a.zip")])
            self.assertEqual(destination.read_bytes(), b"cached")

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


class OfferedFileTests(SimpleTestCase):
    """A zip on disk is used as it is, and compared with the file BCAD offers by size (#369)."""

    URL = "https://example.test/2026%20Export.zip"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name) / "bcad_certified_2026.zip"
        self.archive.write_bytes(b"x" * 13_808)
        self.site = FakeBcad()

    def get_archive(self, *, force: bool = False, dry_run: bool = False) -> str:
        with self.site.online():
            return download_archive(
                self.URL, self.archive, force=force, dry_run=dry_run, log=lambda _: None
            )

    def test_a_file_of_another_size_is_named_in_a_warning_and_gives_no_address(self):
        self.site.files[self.URL] = b"y" * 14_120

        with self.assertLogs("brazos_cad", "WARNING") as logs:
            address = self.get_archive()

        self.assertEqual(address, "")
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "Using bcad_certified_2026.zip from disk (13,808 bytes), not the file BCAD "
                "offers now: https://example.test/2026%20Export.zip (14,120 bytes). To load "
                "BCAD's, run this again with --force and without --skip-extract."
            ],
        )
        self.assertEqual(self.site.requests, [("HEAD", self.URL)])
        self.assertEqual(self.archive.stat().st_size, 13_808)

    def test_a_file_of_the_same_size_gives_its_address_without_a_warning(self):
        self.site.files[self.URL] = b"y" * 13_808

        with self.assertNoLogs("brazos_cad", "WARNING"):
            self.assertEqual(self.get_archive(), self.URL)

        self.assertEqual(self.site.requests, [("HEAD", self.URL)])

    def test_a_size_bcad_does_not_give_is_a_warning_of_its_own(self):
        same_size = {"Content-Length": "13808"}
        for answer in (
            requests.ConnectionError("connection refused"),
            requests.Timeout("no answer"),
            (404, same_size),
            (405, {"Content-Length": "0"}),
            (503, same_size),
            (200, {}),
            (200, {"Content-Length": "0"}),
            (200, {"Content-Length": "unknown"}),
        ):
            with self.subTest(answer=answer):
                self.site.heads[self.URL] = answer

                with self.assertLogs("brazos_cad", "WARNING") as logs:
                    address = self.get_archive()

                self.assertEqual(address, "")
                self.assertEqual(
                    [record.getMessage() for record in logs.records],
                    [
                        "Using bcad_certified_2026.zip from disk (13,808 bytes). BCAD did not "
                        "give the size of https://example.test/2026%20Export.zip, so it can be "
                        "another file. To load BCAD's, run this again with --force and without "
                        "--skip-extract."
                    ],
                )
                self.assertEqual(self.site.requests, [("HEAD", self.URL)])

    def test_the_size_is_that_of_the_file_an_address_leads_to(self):
        moved = "https://example.test/moved.zip"
        self.site.heads[self.URL] = (301, {"Location": moved, "Content-Length": "162"})
        self.site.files[moved] = b"y" * 13_808

        with self.assertNoLogs("brazos_cad", "WARNING"):
            self.assertEqual(self.get_archive(), self.URL)

        self.assertEqual(self.site.requests, [("HEAD", self.URL), ("HEAD", moved)])

    def test_a_forced_download_asks_for_no_size(self):
        self.site.files[self.URL] = b"y" * 14_120

        with self.assertNoLogs("brazos_cad", "WARNING"):
            self.assertEqual(self.get_archive(force=True), self.URL)

        self.assertEqual(self.site.requests, [("GET", self.URL)])
        self.assertEqual(self.archive.stat().st_size, 14_120)

    def test_a_forced_dry_run_uses_the_zip_on_disk(self):
        self.site.files[self.URL] = b"y" * 14_120

        with self.assertLogs("brazos_cad", "WARNING") as logs:
            self.assertEqual(self.get_archive(force=True, dry_run=True), "")

        self.assertIn("not the file BCAD offers now", logs.output[0])
        self.assertEqual(self.site.requests, [("HEAD", self.URL)])
        self.assertEqual(self.archive.stat().st_size, 13_808)

    def test_a_dry_run_without_a_zip_asks_nothing(self):
        self.archive.unlink()

        for force in (False, True):
            with self.subTest(force=force):
                self.assertEqual(self.get_archive(force=force, dry_run=True), "")
                self.assertEqual(self.site.requests, [])
                self.assertFalse(self.archive.exists())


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

    def test_an_archive_with_missing_bytes_is_not_a_valid_zip(self):
        content = random.Random(372).randbytes(1000)
        for method in ZIP_METHODS:
            for place, start in (("start", 0), ("middle", 1000)):
                with self.subTest(method=method, place=place), tempfile.TemporaryDirectory() as tmp:
                    archive = Path(tmp) / "cut.zip"
                    with zipfile.ZipFile(archive, "w", method) as zf:
                        zf.writestr("first.txt", content)
                        zf.writestr("second.txt", content)
                    cut_out_bytes(archive, start)

                    with self.assertRaises(CommandError) as ctx:
                        extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

                    self.assertEqual(
                        str(ctx.exception),
                        f"Archive is not a valid zip: {archive} "
                        "(some of its bytes are missing or wrong)",
                    )

    def test_a_system_error_while_reading_or_writing_names_the_archive(self):
        for target, number in (
            ("zipfile.ZipExtFile.read", errno.EIO),
            ("zipfile.shutil.copyfileobj", errno.ENOSPC),
        ):
            with self.subTest(target), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "good.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("data.txt", "rows")
                fault = OSError(number, os.strerror(number))

                with patch(target, side_effect=fault), self.assertRaises(CommandError) as ctx:
                    extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

                self.assertEqual(
                    str(ctx.exception),
                    f"Archive cannot be read or extracted: {archive} "
                    f"([Errno {number}] {os.strerror(number)})",
                )

    def test_encrypted_archive_raises_command_error_naming_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "encrypted.zip"
            write_encrypted_archive(archive, "data.txt")

            with self.assertRaises(CommandError) as ctx:
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertIn(str(archive), str(ctx.exception))

    def _deflate64_archive(self, root: Path, content: bytes = b"rows " * 5000) -> Path:
        archive = root / "deflate64.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("2023 EXPORT/data.txt", content)
        repack_as_deflate64(archive)
        return archive

    def test_an_archive_only_7z_can_decompress_is_extracted_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._deflate64_archive(Path(tmp))
            messages: list[str] = []

            extract_zip(archive, Path(tmp) / "out", dry_run=False, log=messages.append)

            extracted = (Path(tmp) / "out" / "2023 EXPORT" / "data.txt").read_bytes()
        self.assertEqual(extracted, b"rows " * 5000)
        self.assertIn("falling back to 7z", messages[0])

    def test_an_archive_neither_zipfile_nor_7z_can_read_names_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._deflate64_archive(Path(tmp))
            member = "2023 EXPORT/data.txt"
            with zipfile.ZipFile(archive) as zf:
                start = zf.getinfo(member).header_offset + 30 + len(member)
            data = bytearray(archive.read_bytes())
            data[start : start + 8] = b"\xff" * 8
            archive.write_bytes(data)

            with self.assertRaises(CommandError) as ctx:
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertIn(f"7z failed to extract {archive}", str(ctx.exception))

    def test_a_missing_7z_says_what_to_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._deflate64_archive(Path(tmp))
            with (
                patch("counties.brazos.portal.shutil.which", return_value=None),
                self.assertRaises(CommandError) as ctx,
            ):
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertIn(str(archive), str(ctx.exception))
        self.assertIn("Install p7zip-full", str(ctx.exception))

    def test_7z_running_out_of_time_names_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._deflate64_archive(Path(tmp))
            with (
                patch("counties.brazos.portal.SEVEN_ZIP_TIMEOUT", 0),
                self.assertRaises(CommandError) as ctx,
            ):
                extract_zip(archive, Path(tmp) / "out", dry_run=False, log=lambda _: None)

        self.assertEqual(str(ctx.exception), f"7z timed out trying to extract {archive}")

    def test_a_dry_run_never_extracts_with_7z(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "newer-format.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("data.txt", "rows")
            data = bytearray(archive.read_bytes())
            # The zip version a reader needs: ``zipfile`` refuses this one when it opens it.
            data[data.rindex(b"PK\x01\x02") + 6] = 200
            archive.write_bytes(data)

            extract_zip(archive, Path(tmp) / "out", dry_run=True, log=lambda _: None)

            self.assertFalse((Path(tmp) / "out").exists())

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

    def test_a_file_without_a_usable_name_is_refused_before_anything_is_extracted(self):
        for name, dry_run in product(("", ".", "./.", "x/.."), (False, True)):
            with self.subTest(name=name, dry_run=dry_run), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "unnamed.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("data.txt", "rows")
                    if name:
                        zf.writestr(name, "rows")
                if not name:
                    add_member_without_a_name(archive)
                extract_dir = Path(tmp) / "out"
                extract_dir.mkdir()

                with self.assertRaises(CommandError) as ctx:
                    extract_zip(archive, extract_dir, dry_run=dry_run, log=lambda _: None)

                self.assertEqual(
                    str(ctx.exception),
                    f"Archive holds a file without a usable name: {archive} ({name!r})",
                )
                self.assertEqual(list(extract_dir.iterdir()), [])

    def test_a_name_of_two_dots_is_an_unsafe_path(self):
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "dots.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("..", "rows")

                with self.assertRaises(CommandError) as ctx:
                    extract_zip(archive, Path(tmp) / "out", dry_run=dry_run, log=lambda _: None)

                self.assertEqual(str(ctx.exception), f"Unsafe zip member path in {archive}: ..")

    def test_an_archive_with_folder_entries_is_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "folders.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                # "./" leads to the root folder itself, as an unusable name does.
                for name in ("./", "x/"):
                    zf.writestr(name, "")
                zf.writestr("x/data.txt", "rows")
            extract_dir = Path(tmp) / "out"

            extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)

            self.assertEqual(self._files(extract_dir), ["x/data.txt"])

    def _folder_with_an_older_file(self) -> tuple[Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        extract_dir = Path(tmp.name) / "out"
        (extract_dir / "older layout").mkdir(parents=True)
        (extract_dir / "older layout" / "data.txt").write_text("older")
        return Path(tmp.name) / "archive.zip", extract_dir

    def _files(self, extract_dir: Path) -> list[str]:
        return sorted(
            str(path.relative_to(extract_dir)) for path in extract_dir.rglob("*") if path.is_file()
        )

    def test_replaces_what_the_folder_held(self):
        archive, extract_dir = self._folder_with_an_older_file()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("data.txt", "newer")

        extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)

        self.assertEqual(self._files(extract_dir), ["data.txt"])

    def test_an_archive_zipfile_cannot_read_still_leaves_no_older_file(self):
        archive, extract_dir = self._folder_with_an_older_file()
        archive.write_bytes(b"not a zip")

        with self.assertRaises(CommandError):
            extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)
        self.assertEqual(self._files(extract_dir), [])

        archive, extract_dir = self._folder_with_an_older_file()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("data.txt", "newer " * 5000)
        repack_as_deflate64(archive)

        extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)
        self.assertEqual(self._files(extract_dir), ["data.txt"])

    def test_a_dry_run_or_a_missing_archive_leaves_the_folder_alone(self):
        archive, extract_dir = self._folder_with_an_older_file()

        with self.assertRaises(CommandError):
            extract_zip(archive, extract_dir, dry_run=False, log=lambda _: None)
        self.assertEqual(self._files(extract_dir), ["older layout/data.txt"])

        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("data.txt", "newer")
        extract_zip(archive, extract_dir, dry_run=True, log=lambda _: None)
        self.assertEqual(self._files(extract_dir), ["older layout/data.txt"])


class ResolveTimestampedFileTests(SimpleTestCase):
    def _resolve(self, *names: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            for name in names:
                path = Path(tmp) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            resolved = resolve_timestamped_file(Path(tmp), "INFO.TXT")
            assert resolved is not None
            return str(resolved.relative_to(tmp))

    def test_returns_the_latest_timestamp_whichever_folder_holds_it(self):
        july, september = "2026-07-23_002022_INFO.TXT", "2026-09-01_101500_INFO.TXT"
        nested = "2026 CERTIFICATION EXPORT"

        self.assertEqual(self._resolve(july, f"{nested}/{september}"), f"{nested}/{september}")
        self.assertEqual(self._resolve(f"{nested}/{july}", september), september)
        self.assertEqual(self._resolve(f"z/{july}", f"a/{september}"), f"a/{september}")

    def test_a_copy_without_a_timestamp_is_the_oldest(self):
        dated = "2026-07-23_002022_INFO.TXT"

        self.assertEqual(self._resolve("INFO.TXT", dated), dated)
        self.assertEqual(self._resolve("z/INFO.TXT", f"a/{dated}"), f"a/{dated}")

    def test_copies_without_a_timestamp_keep_their_path_order(self):
        self.assertEqual(self._resolve("a/INFO.TXT", "b/INFO.TXT"), "b/INFO.TXT")
