"""Behavior tests for Harris DownloadManager and ExtractManager boundaries."""

from __future__ import annotations

import io
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests
from django.test import SimpleTestCase
from requests.adapters import BaseAdapter

from counties.common.import_source_digests import PROVENANCE_FILENAME
from counties.common.tests.member_places import (
    MEMBERS,
    MISPLACED,
    good_archives,
    misplaced_archives,
)
from counties.harris.etl_pipeline.config import DataSource, DownloadConfig, ETLConfig, RetryConfig
from counties.harris.etl_pipeline.download import DownloadManager, DownloadResult
from counties.harris.etl_pipeline.extract import ExtractManager, replace_extract
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.damaged_archives import break_checksum, corrupt_member


class _FakeAdapter(BaseAdapter):
    """Minimal requests transport adapter for exercising DownloadManager."""

    def __init__(self, handler):
        super().__init__()
        self.handler = handler

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        status, headers, body = self.handler(request, verify=verify)
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.headers.update(headers)
        response.raw = io.BytesIO(body)
        response.request = request
        return response

    def close(self) -> None:
        pass


def _make_config(root: Path, *, max_retries: int = 1, skip_if_unchanged: bool = False) -> ETLConfig:
    return ETLConfig(
        download_dir=root / "downloads",
        extract_dir=root / "extracted",
        download=DownloadConfig(
            skip_if_unchanged=skip_if_unchanged,
            verify_ssl=True,
            retry=RetryConfig(
                max_retries=max_retries, initial_delay=0.0, max_delay=0.0, jitter=False
            ),
        ),
    )


def _source(
    source_id: HcadSourceId,
    *,
    name: str | None = None,
    filename: str | None = None,
    url: str | None = None,
) -> DataSource:
    base = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id)
    return replace(
        base,
        name=name or base.name,
        filename=filename or base.filename,
        url_template=url or base.url_template,
        extract_dirname=name or base.extract_dirname,
    )


class DownloadManagerBoundaryTests(SimpleTestCase):
    def test_malformed_content_length_does_not_crash_head_or_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _make_config(root, skip_if_unchanged=True)
            src = _source(
                HcadSourceId.REAL_ACCOUNT_OWNER,
                name="real_acct",
                filename="Real_acct.zip",
                url="https://example.invalid/Real_acct.zip",
            )
            local_file = config.download_dir / src.filename
            local_file.parent.mkdir(parents=True, exist_ok=True)
            local_file.write_bytes(b"old-data")

            def handler(request, *, verify):
                self.assertTrue(verify)
                if request.method == "HEAD":
                    return (
                        200,
                        {
                            "Content-Length": "not-a-number",
                            "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT",
                        },
                        b"",
                    )
                return 200, {"Content-Length": "bad"}, b"fresh-payload"

            manager = DownloadManager(config)
            adapter = _FakeAdapter(handler)
            manager.session.mount("https://", adapter)

            result = manager.download_file(src)

            self.assertTrue(result.success)
            self.assertEqual(result.bytes_downloaded, len(b"fresh-payload"))
            self.assertEqual(local_file.read_bytes(), b"fresh-payload")

    def test_retry_exhaustion_sets_source_url_and_exact_attempt_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _make_config(root, max_retries=2)
            src = _source(
                HcadSourceId.REAL_BUILDING_LAND,
                name="building",
                filename="Building.zip",
                url="https://example.invalid/Building.zip",
            )
            seen_gets = 0

            def handler(request, *, verify):
                nonlocal seen_gets
                if request.method == "HEAD":
                    return 200, {}, b""
                seen_gets += 1
                raise requests.ConnectionError("boom")

            manager = DownloadManager(config)
            manager.session.mount("https://", _FakeAdapter(handler))

            result = manager.download_file(src)

            self.assertFalse(result.success)
            self.assertEqual(result.attempts, 3)
            self.assertEqual(seen_gets, 3)
            self.assertEqual(result.source_url, src.url_template)

    def _download_unposted(self, **manager_options) -> tuple[DownloadResult, list[tuple[str, str]]]:
        """Download 2026's hearings from a site that answers 404; return the requests made."""
        requested: list[tuple[str, str]] = []

        def handler(request, *, verify):
            requested.append((request.method, request.url.split("/CAMA/")[1]))
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), max_retries=1)
            manager = DownloadManager(config, data_year=2026, **manager_options)
            manager.session.mount("https://", _FakeAdapter(handler))
            result = manager.download_file(_source(HcadSourceId.HEARING_FILES))
        self.assertFalse(result.success)
        return result, requested

    def test_a_404_falls_back_to_the_year_before_and_is_retried(self):
        result, requested = self._download_unposted()

        self.assertEqual(
            requested,
            [
                ("HEAD", "2026/Hearing_files.zip"),
                ("HEAD", "2025/Hearing_files.zip"),
                ("GET", "2025/Hearing_files.zip"),
                ("GET", "2025/Hearing_files.zip"),
            ],
        )
        self.assertEqual(result.attempts, 2)

    def test_an_exact_year_404_is_reported_as_not_found_after_one_request(self):
        with self.assertNoLogs("download_manager", level="WARNING"):
            result, requested = self._download_unposted(exact_year=True)

        self.assertEqual(requested, [("GET", "2026/Hearing_files.zip")])
        self.assertTrue(result.not_found)

    def test_a_failure_other_than_404_is_not_reported_as_not_found(self):
        for status in (403, 410, 500, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                manager = DownloadManager(_make_config(Path(tmp)), data_year=2026, exact_year=True)
                manager.session.mount(
                    "https://", _FakeAdapter(lambda request, *, verify, s=status: (s, {}, b""))
                )

                result = manager.download_file(_source(HcadSourceId.HEARING_FILES))

                self.assertEqual((result.success, result.not_found), (False, False))
                self.assertEqual(result.attempts, 2)

    def test_download_batch_returns_results_in_input_source_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _make_config(root, max_retries=0)
            slow = _source(
                HcadSourceId.REAL_ACCOUNT_OWNER,
                name="slow",
                filename="slow.zip",
                url="https://example.invalid/slow.zip",
            )
            fast = _source(
                HcadSourceId.REAL_BUILDING_LAND,
                name="fast",
                filename="fast.zip",
                url="https://example.invalid/fast.zip",
            )

            def handler(request, *, verify):
                if request.method == "HEAD":
                    return 200, {}, b""
                if request.url.endswith("slow.zip"):
                    time.sleep(0.05)
                    return 200, {}, b"slow-bytes"
                return 200, {}, b"fast-bytes"

            manager = DownloadManager(config)
            manager.session.mount("https://", _FakeAdapter(handler))

            results = manager.download_batch([slow, fast], max_parallel=2)

            self.assertEqual([r.source.name for r in results], ["slow", "fast"])
            self.assertTrue(all(r.success for r in results))


class InterruptedBatchTests(SimpleTestCase):
    """An interrupted batch of nine files, three at once, starts no further download (#374)."""

    def interrupt(self, error: BaseException, *, while_queuing: bool = False) -> None:
        """Raise ``error`` when the first download ends, or while the sixth is queued."""
        started: list[str] = []
        three_started, pool_closes = threading.Event(), threading.Event()

        def answer(request, *, verify):
            if request.method == "GET":
                started.append(request.url)
                if len(started) == 3:
                    three_started.set()
                # The first one ends once three have started, the others once the pool closes.
                (three_started if request.url == started[0] else pool_closes).wait(30)
            return 200, {}, b"whole"

        class Pool(ThreadPoolExecutor):
            queued = 0

            def submit(self, *args, **kwargs):
                self.queued += 1
                if while_queuing and self.queued == 6:
                    three_started.wait(30)
                    raise error
                return super().submit(*args, **kwargs)

            def __exit__(self, *exc_info):
                pool_closes.set()
                return super().__exit__(*exc_info)

        def one_ended(name: str, current: int, total: int) -> None:
            raise error

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("counties.harris.etl_pipeline.download.ThreadPoolExecutor", Pool),
        ):
            manager = DownloadManager(_make_config(Path(tmp)), data_year=2026)
            manager.session.mount("https://", _FakeAdapter(answer))
            with self.assertRaises(type(error)) as raised:
                manager.download_batch(
                    DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources(),
                    max_parallel=3,
                    progress_callback=one_ended,
                )
            files = {path.name: path.read_bytes() for path in manager.download_dir.iterdir()}

        self.assertIs(raised.exception, error)
        # The thread that the first one leaves free can take a fourth before the interruption.
        self.assertIn(len(started), (3, 4))
        self.assertEqual(list(files.values()), [b"whole"] * len(started))
        self.assertFalse([name for name in files if not name.endswith(".zip")])

    def test_an_interruption_when_the_first_download_ends(self):
        for error in (KeyboardInterrupt(), ValueError("any other exception")):
            with self.subTest(type(error).__name__):
                self.interrupt(error)

    def test_an_interruption_while_the_downloads_are_queued(self):
        self.interrupt(KeyboardInterrupt(), while_queuing=True)


class ExtractManagerBoundaryTests(SimpleTestCase):
    def test_verify_archive_rejects_unknown_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            unknown = Path(tmp) / "payload.bin"
            unknown.write_bytes(b"binary")
            manager = ExtractManager(_make_config(Path(tmp)))

            self.assertFalse(manager.verify_archive(unknown))

    def test_verify_archive_names_the_zip_that_it_refuses(self):
        """In each way to fail, as an import can refuse several zips (#773)."""
        member = "real_acct.txt"

        def put_a_folder_in_its_place(archive: Path) -> None:
            archive.unlink()
            archive.mkdir()  # Opening it is an ``OSError``.

        for damage, message in (
            (
                lambda archive: break_checksum(archive, member),
                "Corrupt file in archive Real_acct_owner.zip: real_acct.txt",
            ),
            (
                lambda archive: archive.write_bytes(b"<html>"),
                "Invalid ZIP file Real_acct_owner.zip: File is not a zip file",
            ),
            (put_a_folder_in_its_place, "Error validating ZIP Real_acct_owner.zip: "),
            (
                lambda archive: corrupt_member(archive, member),
                "Unreadable ZIP file Real_acct_owner.zip: ",
            ),
        ):
            with self.subTest(message), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "Real_acct_owner.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(member, "account\n" * 100)
                damage(archive)
                manager = ExtractManager(_make_config(Path(tmp)))

                with patch.object(manager.logger, "error") as error:
                    self.assertFalse(manager.verify_archive(archive))

                error.assert_called_once()
                self.assertTrue(error.call_args.args[0].startswith(message), error.call_args)

    def test_extract_archive_rejects_zip_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _make_config(root)
            config.download_dir.mkdir(parents=True, exist_ok=True)
            zip_path = config.download_dir / "evil.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("../real_acct.txt", "pwned")

            src = _source(
                HcadSourceId.REAL_ACCOUNT_OWNER,
                name="evilzip",
                filename="evil.zip",
                url="https://example.invalid/evil.zip",
            )
            manager = ExtractManager(config)
            result = manager.extract_archive(src, archive_path=zip_path, validate=False)

            self.assertFalse(result.success)
            self.assertFalse((root / "extracted" / "real_acct.txt").exists())

    def test_missing_archive_preserves_existing_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _make_config(root)
            src = _source(
                HcadSourceId.REAL_ACCOUNT_OWNER,
                name="real_acct",
                filename="Real_acct.zip",
                url="https://example.invalid/Real_acct.zip",
            )
            dest_dir = config.extract_dir / src.extract_dirname
            dest_dir.mkdir(parents=True, exist_ok=True)
            provenance_path = dest_dir / PROVENANCE_FILENAME
            provenance_path.write_text('{"archive": "ok"}', encoding="utf-8")

            manager = ExtractManager(config)
            result = manager.extract_archive(src, archive_path=config.download_dir / src.filename)

            self.assertFalse(result.success)
            self.assertTrue(provenance_path.exists())


class MemberPlaceTests(SimpleTestCase):
    """Zips whose directory gives a member a wrong place, or an unusual one (#738)."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.folder = self.root / "out"
        config = _make_config(self.root)
        config.download_dir.mkdir(exist_ok=True)
        self.manager = ExtractManager(config)

    def files(self, folder: Path) -> dict[str, bytes]:
        return {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file()
        }

    def test_replace_extract_refuses_a_member_that_starts_where_none_can(self):
        for archive in misplaced_archives(self.root):
            with archive.open("rb") as stream:
                for source in (archive, stream, io.BytesIO(archive.read_bytes())):
                    with self.subTest(archive.name, source=type(source).__name__):
                        with self.assertRaises(zipfile.BadZipFile) as raised:
                            replace_extract(source, self.folder)
                        self.assertEqual(str(raised.exception), MISPLACED)
                        self.assertFalse(self.folder.exists())

    def test_the_extract_manager_refuses_a_member_that_starts_where_none_can(self):
        for archive in misplaced_archives(self.manager.download_dir):
            with self.subTest(archive.name):
                self.assertFalse(self.manager.verify_archive(archive))
                with self.assertRaises(zipfile.BadZipFile) as raised:
                    self.manager._extract_zip(archive, self.folder)
                self.assertEqual(str(raised.exception), MISPLACED)
                self.assertFalse(self.folder.exists())

    def test_a_good_zip_with_unusual_places_is_extracted(self):
        for archive in good_archives(self.manager.download_dir):
            with self.subTest(archive.name):
                replace_extract(archive, self.folder)
                self.assertEqual(self.files(self.folder), MEMBERS)
                self.assertTrue(self.manager.verify_archive(archive))
                extracted = self.root / archive.stem
                self.manager._extract_zip(archive, extracted)
                self.assertEqual(self.files(extracted), MEMBERS)
