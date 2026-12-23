"""What ``download_hcad`` leaves in the extract directory, and what the import then loads."""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import resource
import signal
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS
from counties.harris.models import DownloadRecord
from counties.harris.tasks_new import DownloadInProgress, download_and_extract_hcad, sole_download
from counties.harris.tests.damaged_archives import (
    break_checksum,
    corrupt_member_part_way,
    encrypt_member,
)
from counties.harris.tests.jur_exempt_sources import (
    TAX_YEAR,
    VALUE_MEMBER,
    members,
    stored,
    whole,
    write_archive,
    write_folder,
)
from counties.harris.tests.test_tasks_new import FakeResponse, make_zip_bytes

ARCHIVE = "Real_jur_exempt.zip"
FOLDER = "Real_jur_exempt"

#: Every other archive the command handles, in order, with the folder each extracts to.
#: Real_jur_exempt.zip comes after the first three.
OTHER_FOLDERS = (
    "Real_acct_owner",
    "Real_acct_ownership_history",
    "Real_building_land",
    "Code_description_real",
    "PP_files",
    "Code_description_pp",
    "Hearing_files",
    "Parcels",
)
RESULT_KEYS = {"filename", "url", "local", "extracted", "optional", "skipped"}


def corrupt(archive: Path) -> None:
    corrupt_member_part_way(archive, VALUE_MEMBER)


def wrong_checksum(archive: Path) -> None:
    break_checksum(archive, VALUE_MEMBER)


def encrypted(archive: Path) -> None:
    encrypt_member(archive, VALUE_MEMBER)


def not_a_zip(archive: Path) -> None:
    archive.write_text("<html>Service unavailable</html>", encoding="utf-8")


def undamaged(archive: Path) -> None:
    pass


@contextmanager
def full_disk() -> Iterator[None]:
    """Fail any write past 512 KiB, which only the extracted ``jur_value.txt`` reaches."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


#: How an extraction fails: the damage to the archive, and the conditions it runs under.
FAILURES: dict[str, tuple[Callable[[Path], None], Callable]] = {
    "corrupt data": (corrupt, nullcontext),
    "wrong checksum": (wrong_checksum, nullcontext),
    "encrypted member": (encrypted, nullcontext),
    "not a zip": (not_a_zip, nullcontext),
    "write error": (undamaged, full_disk),
}


class DownloadHcadTestCase(TestCase):
    """Runs ``download_hcad`` over folders of its own, with HCAD's answers faked."""

    def setUp(self):
        self._start_empty()

    def _start_empty(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.downloads = self.root / "downloads"
        self.extracted = self.root / "extracted"
        settings = override_settings(
            HCAD_DOWNLOAD_DIR=self.downloads, HCAD_EXTRACT_DIR=self.extracted
        )
        settings.enable()
        self.addCleanup(settings.disable)
        #: What HCAD serves for an archive; ``None`` means it has none.
        self.served: dict[str, bytes | None] = {}
        self.requested: list[str] = []
        self.during_request: Callable[[str], None] = lambda url: None
        self.output = io.StringIO()

    def _serve(self, damage: Callable[[Path], None], *, archive: str = ARCHIVE) -> None:
        served = write_archive(self.root / "served.zip", "newer")
        damage(served)
        self.served[archive] = served.read_bytes()

    def _download(self) -> None:
        def get(url, stream=True, timeout=300):
            self.during_request(url)
            self.requested.append(url)
            filename = url.rsplit("/", 1)[1]
            if filename.startswith("Parcels_"):
                filename = "Parcels.zip"
            content = self.served.get(filename, make_zip_bytes())
            if content is None:
                return FakeResponse(url=url, status_code=404)
            return FakeResponse(url=url, content=content)

        self.output = io.StringIO()
        with patch("counties.harris.tasks_new.requests.get", side_effect=get):
            call_command("download_hcad", stdout=self.output)

    def _download_failing(self, failure: str, archive: str = ARCHIVE) -> Exception | None:
        """Serve an archive that cannot be extracted; return the error the command ended with."""
        damage, conditions = FAILURES[failure]
        self._serve(damage, archive=archive)
        try:
            with conditions():
                self._download()
        except Exception as exc:
            return exc
        return None

    def _results(self) -> dict[str, dict]:
        """Read the results by archive from the JSON the command printed."""
        text = self.output.getvalue()
        results = json.loads(text[text.index("[\n") :])
        return {result["filename"]: result for result in results}

    def _extracted_folders(self) -> list[str]:
        return sorted(path.name for path in self.extracted.iterdir())

    def _import(self, **options) -> None:
        call_command(
            "import_hcad_jur_exempt",
            tax_year=TAX_YEAR,
            all_accounts=True,
            stdout=io.StringIO(),
            **options,
        )


class DownloadHcadTests(DownloadHcadTestCase):
    def test_an_optional_archive_that_cannot_be_extracted_leaves_no_folder(self):
        for failure in FAILURES:
            for older_folder in (False, True):
                with self.subTest(failure=failure, older_folder=older_folder):
                    self._start_empty()
                    if older_folder:
                        write_folder(self.extracted / FOLDER, "older")

                    self._download_failing(failure)

                    self.assertEqual(self._extracted_folders(), sorted(OTHER_FOLDERS))

    def test_an_optional_archive_that_cannot_be_extracted_fails_the_command_at_the_end(self):
        for failure in FAILURES:
            with self.subTest(failure=failure):
                self._start_empty()
                DownloadRecord.objects.all().delete()

                error = self._download_failing(failure)

                self.assertIsInstance(error, CommandError)
                self.assertIn(ARCHIVE, str(error))
                self.assertNotIn("Done.", self.output.getvalue())
                results = self._results()
                self.assertEqual(set(results), {f"{name}.zip" for name in (FOLDER, *OTHER_FOLDERS)})
                for filename, result in results.items():
                    self.assertEqual(set(result), RESULT_KEYS)
                    self.assertEqual(result["extracted"], filename != ARCHIVE)
                    self.assertFalse(result["skipped"])
                self.assertEqual(
                    set(DownloadRecord.objects.filter(extracted=False).values_list("filename")),
                    {(ARCHIVE,)},
                )

    def test_the_error_names_every_archive_that_could_not_be_extracted(self):
        self.served = {ARCHIVE: b"not a zip", "Hearing_files.zip": b"not a zip"}

        with self.assertRaises(CommandError) as raised:
            self._download()

        self.assertIn(ARCHIVE, str(raised.exception))
        self.assertIn("Hearing_files.zip", str(raised.exception))
        self.assertNotIn("PP_files.zip", str(raised.exception))

    def test_replacing_the_damaged_zip_is_enough_to_import_it(self):
        for failure in FAILURES:
            with self.subTest(failure=failure):
                self._start_empty()
                TaxUnitRate.objects.all().delete()
                PropertyJurisdictionExemption.objects.all().delete()
                self._download_failing(failure)

                write_archive(self.downloads / ARCHIVE, "newer")
                self._import()

                self.assertEqual(stored(), whole("newer"))

    def test_a_failed_extraction_over_an_older_folder_is_never_imported(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        for failure, (damage, _conditions) in FAILURES.items():
            if damage is undamaged:
                continue  # the zip itself is good, so the import may load it
            with self.subTest(failure=failure):
                self._start_empty()
                write_folder(self.extracted / FOLDER, "older")
                self._download_failing(failure)

                with self.assertRaisesMessage(CommandError, ARCHIVE):
                    self._import()

                self.assertEqual(stored(), whole("loaded"))

    def test_a_required_archive_that_cannot_be_extracted_raises_at_once(self):
        for failure in FAILURES:
            for older_folder in (False, True):
                with self.subTest(failure=failure, older_folder=older_folder):
                    self._start_empty()
                    if older_folder:
                        write_folder(self.extracted / "Real_acct_owner", "older")

                    error = self._download_failing(failure, archive="Real_acct_owner.zip")

                    self.assertIsInstance(error, ZIP_READ_ERRORS)
                    self.assertEqual(self._extracted_folders(), [])
                    self.assertEqual(
                        [path.name for path in self.downloads.iterdir()], ["Real_acct_owner.zip"]
                    )
                    self.assertNotIn('"filename"', self.output.getvalue())

    def test_an_optional_archive_that_hcad_does_not_have_is_not_a_failure(self):
        self.served[ARCHIVE] = None
        folder = write_folder(self.extracted / FOLDER, "older")
        before = {path.name: path.read_bytes() for path in folder.iterdir()}

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        result = self._results()[ARCHIVE]
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertTrue(result["skipped"])
        self.assertFalse(result["extracted"])
        self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir()}, before)

    def test_a_good_archive_replaces_the_older_folder(self):
        folder = write_folder(self.extracted / FOLDER, "older")
        (folder / "only_in_the_older_archive.txt").write_text("older")
        permissions = folder.stat().st_mode
        # What a run that was killed part way leaves behind.
        write_folder(self.extracted / f"{FOLDER}.partial", "older")
        self._serve(undamaged)

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(self._extracted_folders(), sorted((FOLDER, *OTHER_FOLDERS)))
        self.assertEqual(
            {path.name: path.read_text() for path in folder.iterdir()}, members("newer")
        )
        self.assertEqual(folder.stat().st_mode, permissions)

    def test_the_older_folder_is_gone_before_extraction_starts(self):
        """A process killed while extracting must not leave it beside the newer zip."""
        folder = write_folder(self.extracted / FOLDER, "older")
        self._serve(undamaged)
        while_extracting = []
        extractall = zipfile.ZipFile.extractall

        def observe(archive, path):
            if Path(archive.filename).name == ARCHIVE:
                while_extracting.append(folder.exists())
            extractall(archive, path)

        with patch.object(zipfile.ZipFile, "extractall", observe):
            self._download()

        self.assertEqual(while_extracting, [False])


def _hold_download(folder: Path, held) -> None:
    with sole_download(folder):
        held.set()
        time.sleep(60)


class ConcurrentDownloadTests(DownloadHcadTestCase):
    """Two downloads never write to the same folders at once (#313)."""

    def test_a_second_download_stops_at_once_and_the_first_one_finishes(self):
        refused: list[tuple[Exception, int]] = []

        def start_another(url: str) -> None:
            if refused:
                return
            requested = len(self.requested)
            for start in (self._download, download_and_extract_hcad.run):
                with self.assertRaises((CommandError, DownloadInProgress)) as raised:
                    start()
                refused.append((raised.exception, len(self.requested) - requested))

        self.during_request = start_another

        self._download()

        self.assertEqual(
            [(type(error), requested) for error, requested in refused],
            [(CommandError, 0), (DownloadInProgress, 0)],
        )
        for error, _ in refused:
            self.assertIn("Another HCAD download is running", str(error))
        self.assertEqual(self._extracted_folders(), sorted((FOLDER, *OTHER_FOLDERS)))

    def test_a_finished_or_failed_download_does_not_stop_the_next(self):
        self._download_failing("not a zip", archive="Real_acct_owner.zip")
        self.served = {}

        for _ in range(2):
            self._download()
            self.assertIn("Done.", self.output.getvalue())

    def test_a_killed_download_does_not_stop_the_next(self):
        self.downloads.mkdir()
        fork = multiprocessing.get_context("fork")
        held = fork.Event()
        killed = fork.Process(target=_hold_download, args=(self.downloads, held))
        killed.start()
        self.assertTrue(held.wait(15))
        with self.assertRaisesMessage(CommandError, "Another HCAD download is running"):
            self._download()

        os.kill(killed.pid, signal.SIGKILL)
        killed.join(15)

        self._download()
        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(
            sorted(path.name for path in self.downloads.iterdir()),
            sorted(f"{name}.zip" for name in (FOLDER, *OTHER_FOLDERS)),
        )
