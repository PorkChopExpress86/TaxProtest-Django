"""What ``download_hcad`` leaves in the extract directory, and what the import then loads.

Also how it and the other commands that change the HCAD files keep each other out.
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import re
import resource
import shlex
import signal
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import Mock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS
from counties.harris.hcad_files import DownloadInProgress, sole_download
from counties.harris.models import DownloadRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tasks_new import download_and_extract_hcad
from counties.harris.tests.damaged_archives import (
    add_nameless_file,
    break_checksum,
    corrupt_member_part_way,
    encrypt_member,
)
from counties.harris.tests.hcad_imports import HcadSite
from counties.harris.tests.jur_exempt_sources import (
    TAX_YEAR,
    VALUE_MEMBER,
    members,
    stored,
    whole,
    write_archive,
    write_folder,
)
from counties.harris.tests.test_tasks_new import make_zip_bytes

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
#: The catalog's order, in which the command handles them.
CATALOG_ORDER = [f"{name}.zip" for name in (*OTHER_FOLDERS[:3], FOLDER, *OTHER_FOLDERS[3:])]
TAX = HcadSourceId.REAL_JUR_EXEMPT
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
    """Fail any write past 128 KiB, which only the extracted ``jur_value.txt`` reaches."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024, hard))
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
    "file without a name": (add_nameless_file, nullcontext),
    "write error": (undamaged, full_disk),
}


class DownloadHcadTestCase(HcadSite, TestCase):
    """Runs ``download_hcad`` over folders of its own, with HCAD's answers faked."""

    def setUp(self):
        super().setUp()
        self._start_empty()

    def _start_empty(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.downloads = self.root / "downloads"
        self.extracted = self.root / "extracted"
        settings = override_settings(
            HCAD_DOWNLOAD_DIR=self.downloads,
            HCAD_EXTRACT_DIR=self.extracted,
            HCAD_LOG_DIR=self.root / "logs",
        )
        settings.enable()
        self.addCleanup(settings.disable)
        #: What HCAD serves for an archive; ``None`` means it has none.
        self.served: dict[str, bytes | None] = {}
        self.requested.clear()
        self.methods.clear()
        self.output = io.StringIO()

    def _serve(self, damage: Callable[[Path], None], *, archive: str = ARCHIVE) -> None:
        served = write_archive(self.root / "served.zip", "newer")
        damage(served)
        self.served[archive] = served.read_bytes()

    def _download(self) -> None:
        """Run ``download_hcad``. HCAD has this year's file of every archive not in ``served``."""
        year, other = datetime.now().year, make_zip_bytes()
        posted = {
            self.url(year, source.source_id): self.served.get(source.filename, other)
            for source in DEFAULT_HCAD_SOURCE_CATALOG.all_sources()
        }
        answers = {url: 404 if content is None else content for url, content in posted.items()}
        self.output = io.StringIO()
        with patch.dict(self.site, answers | self.site), self.serving():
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


class UnavailableArchiveTests(DownloadHcadTestCase):
    """``download_hcad`` when HCAD does not answer with a file, or has no newer one (#526)."""

    def setUp(self):
        super().setUp()
        self.year = datetime.now().year

    def _answer(self, source_id: HcadSourceId, this_year, year_before) -> None:
        self.site[self.url(self.year, source_id)] = this_year
        self.site[self.url(self.year - 1, source_id)] = year_before

    def _place_older_files(self) -> dict[str, bytes]:
        self.downloads.mkdir()
        write_archive(self.downloads / ARCHIVE, "older")
        write_folder(self.extracted / FOLDER, "older")
        return self._tax_files()

    def _tax_files(self) -> dict[str, bytes]:
        """Everything in the download folder and the extracted folder of the tax archive."""
        paths = [*self.downloads.glob(f"{ARCHIVE}*"), *(self.extracted / FOLDER).glob("*")]
        return {str(path.relative_to(self.root)): path.read_bytes() for path in paths}

    def _fails(self) -> str:
        with self.assertRaises(CommandError) as raised:
            self._download()
        self.assertNotIn("Done.", self.output.getvalue())
        return str(raised.exception)

    def _assert_only_the_tax_archive_is_missing(self) -> None:
        results = self._results()
        self.assertEqual(list(results), CATALOG_ORDER)
        tax = results.pop(ARCHIVE)
        self.assertEqual(
            tax,
            {
                "filename": ARCHIVE,
                "url": None,
                "local": str(self.downloads / ARCHIVE),
                "extracted": False,
                "optional": True,
                "skipped": False,
            },
        )
        self.assertTrue(all(result["extracted"] for result in results.values()))
        self.assertFalse(DownloadRecord.objects.filter(filename=ARCHIVE).exists())

    def test_a_lasting_fault_keeps_the_older_files_and_never_asks_for_the_year_before(self):
        older = self._place_older_files()
        self._answer(TAX, 503, make_zip_bytes())

        error = self._fails()

        self.assertIn(f"Could not download: {ARCHIVE}.", error)
        self.assertIn("files of an earlier download are kept", error)
        self.assertNotIn("Could not extract", error)
        self.assertNotIn(self.url(self.year - 1, TAX), self.requested)
        self.assertEqual(self._tax_files(), older)
        self._assert_only_the_tax_archive_is_missing()

    def test_a_fault_for_either_year_fails_the_command_after_the_other_archives(self):
        for this_year in (503, 404):
            with self.subTest(this_year=this_year):
                self._start_empty()
                DownloadRecord.objects.all().delete()
                self._answer(TAX, this_year, 503)

                self.assertIn(ARCHIVE, self._fails())

                self._assert_only_the_tax_archive_is_missing()

    def test_a_passing_fault_is_retried_at_this_years_address(self):
        url = self.url(self.year, TAX)
        self._answer(TAX, 503, make_zip_bytes())

        def recover(requested: str) -> None:
            # The first is the HEAD request, the second the failed download.
            if requested == url and self.requested.count(url) == 2:
                self.site[url] = make_zip_bytes(VALUE_MEMBER, "newer")

        self.during_request = recover

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(self._results()[ARCHIVE]["url"], url)
        self.assertEqual((self.extracted / FOLDER / VALUE_MEMBER).read_text(), "newer")

    def test_the_year_before_is_used_when_hcad_does_not_have_this_years(self):
        self._answer(TAX, 404, make_zip_bytes(VALUE_MEMBER, "year before"))

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(self._results()[ARCHIVE]["url"], self.url(self.year - 1, TAX))
        self.assertEqual((self.extracted / FOLDER / VALUE_MEMBER).read_text(), "year before")

    def _fail_first_request(self, source_id: HcadSourceId, fault: int | Exception) -> None:
        """Answer the first request for this year's file with ``fault``, and later ones with 404."""
        url = self.url(self.year, source_id)
        faults = [fault]

        def answer(requested: str) -> None:
            if requested != url:
                return
            now = faults.pop() if faults else 404
            if isinstance(now, Exception):
                raise now
            self.site[url] = now

        self.during_request = answer

    def _methods_for(self, year: int, source_id: HcadSourceId) -> list[str]:
        url = self.url(year, source_id)
        return [
            method
            for method, requested in zip(self.methods, self.requested, strict=True)
            if requested == url
        ]

    def test_a_404_to_the_download_leads_to_the_year_before(self):
        for fault in (503, requests.ConnectionError("connection lost")):
            for source_id in (TAX, HcadSourceId.REAL_ACCOUNT_OWNER):
                with self.subTest(fault=fault, archive=source_id):
                    self._start_empty()
                    self.site.clear()
                    self._answer(source_id, 404, make_zip_bytes(VALUE_MEMBER, "year before"))
                    self._fail_first_request(source_id, fault)

                    with self.assertLogs("download_manager", level="WARNING") as logged:
                        self._download()

                    self.assertIn("Done.", self.output.getvalue())
                    source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id)
                    result = self._results()[source.filename]
                    self.assertEqual(result["url"], self.url(self.year - 1, source_id))
                    self.assertEqual((result["skipped"], result["extracted"]), (False, True))
                    extracted = self.extracted / source.filename.removesuffix(".zip")
                    self.assertEqual((extracted / VALUE_MEMBER).read_text(), "year before")
                    self.assertEqual(self._methods_for(self.year, source_id).count("GET"), 1)
                    (warning,) = logged.records
                    self.assertIn(
                        f"{self.url(self.year, source_id)} returned 404. "
                        f"Falling back to {self.url(self.year - 1, source_id)}",
                        warning.getMessage(),
                    )

    def test_an_archive_is_skipped_when_both_downloads_answer_404(self):
        self._answer(TAX, 404, 404)
        self._fail_first_request(TAX, 503)

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        result = self._results()[ARCHIVE]
        self.assertEqual((result["url"], result["skipped"]), (None, True))
        self.assertIn("GET", self._methods_for(self.year - 1, TAX))

    def test_a_fault_for_the_year_before_after_a_404_to_the_download_fails_the_command(self):
        older = self._place_older_files()
        self._answer(TAX, 404, 503)
        self._fail_first_request(TAX, 503)

        self.assertIn(ARCHIVE, self._fails())

        self.assertEqual(self._tax_files(), older)
        self._assert_only_the_tax_archive_is_missing()

    def test_an_unchanged_file_of_the_year_before_is_kept_after_a_404_to_the_download(self):
        year_before = self.url(self.year - 1, TAX)
        self._answer(TAX, 404, make_zip_bytes(VALUE_MEMBER, "year before"))
        self.dated[year_before] = datetime(2025, 7, 1, tzinfo=UTC)
        self._download()
        self.requested.clear()
        self.methods.clear()
        self._fail_first_request(TAX, 503)

        self._download()

        self.assertEqual(self._results()[ARCHIVE]["url"], year_before)
        self.assertIn("GET", self._methods_for(self.year, TAX))
        self.assertEqual(self._methods_for(self.year - 1, TAX), ["HEAD"])

    def test_a_failed_download_and_a_failed_extraction_each_have_their_sentence(self):
        self._answer(TAX, 503, 503)
        self.served["Hearing_files.zip"] = b"not a zip"

        downloads, extractions = self._fails().split("Could not extract:")

        self.assertIn(f"Could not download: {ARCHIVE}.", downloads)
        self.assertIn("files of an earlier download are kept", downloads)
        self.assertTrue(extractions.startswith(" Hearing_files.zip. No extracted files were kept"))
        self.assertNotIn("earlier", extractions)

    def test_a_required_archive_that_cannot_be_downloaded_stops_the_command_at_once(self):
        buildings = HcadSourceId.REAL_BUILDING_LAND
        for answer in (503, 404):
            with self.subTest(answer=answer):
                self._start_empty()
                self._answer(buildings, answer, answer)

                self.assertIn("Real_building_land.zip", self._fails())

                self.assertNotIn('"filename"', self.output.getvalue())
                asked = {url.rsplit("/", 1)[1] for url in self.requested}
                self.assertEqual(asked, set(CATALOG_ORDER[:3]))

    def test_unchanged_archives_are_extracted_and_recorded_without_a_transfer(self):
        for source in DEFAULT_HCAD_SOURCE_CATALOG.all_sources():
            url = self.url(self.year, source.source_id)
            self.site[url] = make_zip_bytes(VALUE_MEMBER, source.filename)
            self.dated[url] = datetime(2026, 7, 1, tzinfo=UTC)
        self._download()
        first = self._results()
        (self.extracted / FOLDER / VALUE_MEMBER).write_text("damaged")
        self.methods.clear()

        self._download()

        self.assertEqual(set(self.methods), {"HEAD"})
        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(self._results(), first)
        self.assertEqual((self.extracted / FOLDER / VALUE_MEMBER).read_text(), ARCHIVE)
        for filename, result in first.items():
            records = DownloadRecord.objects.filter(
                filename=filename, url=result["url"], extracted=True
            )
            self.assertEqual(records.count(), 2)

    def test_the_advice_replaces_a_zip_that_was_damaged_on_the_way(self):
        """It has the size and the date of HCAD's, so the next run takes it for unchanged."""
        url = self.url(self.year, TAX)
        self.dated[url] = datetime(2026, 7, 1, tzinfo=UTC)
        good = write_archive(self.root / "posted.zip", "newer").read_bytes()
        self._serve(corrupt)
        self.site[url] = self.served[ARCHIVE]
        self.assertEqual(len(self.site[url]), len(good))
        error = self._fails()
        self.site[url] = good

        self.assertIn(f"Move their zips out of {self.downloads}", error)
        (self.downloads / ARCHIVE).unlink()
        self._download()

        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(
            {path.name: path.read_text() for path in (self.extracted / FOLDER).iterdir()},
            members("newer"),
        )

    def test_a_download_that_always_breaks_part_way_keeps_the_older_zip(self):
        older = self._place_older_files()
        self._answer(TAX, make_zip_bytes(VALUE_MEMBER, "newer"), 404)
        arrive = requests.Response.iter_content

        def break_part_way(response, chunk_size):
            if response.url.endswith(ARCHIVE):
                yield response.raw.read(50)
                raise requests.exceptions.ChunkedEncodingError("connection broken")
            yield from arrive(response, chunk_size)

        with patch.object(requests.Response, "iter_content", break_part_way):
            self.assertIn(ARCHIVE, self._fails())

        self.assertEqual(self._tax_files(), older)

        self._download()

        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual((self.extracted / FOLDER / VALUE_MEMBER).read_text(), "newer")


class PrintedAddressTests(DownloadHcadTestCase):
    """``etl_pipeline download`` prints where each file came from (#530)."""

    def _line(self, *, fails: bool = False) -> str:
        """Download the tax archive of 2026 and return the line of its result."""
        output = io.StringIO()
        with self.serving(), self.assertRaises(CommandError) if fails else nullcontext():
            call_command(
                "etl_pipeline",
                *("download", "--source", "Real Jur Exempt", "--year", "2026"),
                stdout=output,
            )
        (line,) = [line for line in output.getvalue().splitlines() if "Real Jur Exempt" in line]
        return line

    def test_a_downloaded_and_then_unchanged_file_shows_its_address(self):
        url = self.url(2026, TAX)
        self.site[url] = make_zip_bytes()
        self.dated[url] = datetime(2026, 7, 1, tzinfo=UTC)

        self.assertIn(url, self._line())
        self.methods.clear()

        self.assertIn(url, self._line())
        self.assertEqual(set(self.methods), {"HEAD"})

    def test_the_address_is_the_year_befores_when_hcad_does_not_have_the_years(self):
        self.site[self.url(2025, TAX)] = make_zip_bytes()

        line = self._line()

        self.assertIn(self.url(2025, TAX), line)
        self.assertNotIn(self.url(2026, TAX), line)

    def test_a_failed_file_shows_its_address_beside_the_error(self):
        self.during_request = Mock(side_effect=requests.ConnectionError("connection refused"))

        line = self._line(fails=True)

        self.assertIn(self.url(2026, TAX), line)
        self.assertIn("connection refused", line)


class Change(NamedTuple):
    """A command, other than ``download_hcad``, that changes the HCAD files."""

    #: Runs it. The argument is called with each line it prints.
    run: Callable[[Callable], None]
    #: The versions of the zip and of the extracted folder that it leaves when it starts from
    #: ``_start_with_older_files``. ``None`` means there is none.
    leaves: tuple[str | None, str | None]


def _etl_pipeline(*arguments: str) -> Callable[[Callable], None]:
    def run(report: Callable) -> None:
        call_command("etl_pipeline", *arguments, stdout=SimpleNamespace(write=report))

    return run


CHANGES = {
    "etl_pipeline download": Change(
        _etl_pipeline("download", "--source", "Real Jur Exempt", "--year", "2026"),
        ("newer", "loaded"),
    ),
    "etl_pipeline extract": Change(_etl_pipeline("extract"), ("older", "older")),
    "etl_pipeline cleanup": Change(_etl_pipeline("cleanup"), ("older", None)),
    "etl_pipeline cleanup --downloads": Change(
        _etl_pipeline("cleanup", "--downloads"), (None, None)
    ),
}


def _hold_download(folder: Path, held) -> None:
    with sole_download(folder):
        held.set()
        time.sleep(60)


@contextmanager
def _zips_stop_part_way(part_way, go_on) -> Iterator[None]:
    """Set ``part_way`` once the start of a zip has arrived. The rest waits for ``go_on``."""

    def arrive(response: requests.Response, chunk_size: int) -> Iterator[bytes]:
        content = response.raw.read()
        if response.request.method == "GET":
            yield content[:50]
            part_way.set()
            go_on.wait(30)
            content = content[50:]
        yield content

    with patch.object(requests.Response, "iter_content", arrive):
        yield


def _download_until_interrupted(ended) -> None:
    """Run ``etl_pipeline download`` until Ctrl-C ends it, whatever its threads still do."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    with suppress(KeyboardInterrupt):
        CHANGES["etl_pipeline download"].run(Mock())
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    ended.set()


class MissingZipAdviceTests(DownloadHcadTestCase):
    def test_the_command_that_the_error_names_downloads_the_zip_of_the_imported_year(self):
        for year, version in ((TAX_YEAR, "newer"), (TAX_YEAR + 1, "older")):
            posted = write_archive(self.root / "posted.zip", version).read_bytes()
            self.site[self.url(year, HcadSourceId.REAL_JUR_EXEMPT)] = posted
        with self.assertRaises(CommandError) as raised:
            self._import()
        advice = re.search(r"python manage\.py (.+?), and", str(raised.exception))
        assert advice is not None

        with self.serving():
            call_command(*shlex.split(advice[1]), stdout=io.StringIO())
        self._import()

        self.assertEqual(stored(), whole("newer"))


class ConcurrentDownloadTests(DownloadHcadTestCase):
    """No two commands or tasks change the HCAD files at once (#313, #327)."""

    def _in_use(self) -> str:
        return (
            f"Another command is changing the HCAD files in {self.downloads}. "
            "Wait for it to end, then try again."
        )

    def _post_newer_zip(self) -> bytes:
        posted = make_zip_bytes(VALUE_MEMBER, "newer")
        self.site[self.url(2026, HcadSourceId.REAL_JUR_EXEMPT)] = posted
        return posted

    def _start_with_older_files(self) -> None:
        """Start with a newer zip posted, an older one, and a folder extracted from neither."""
        self._start_empty()
        self._post_newer_zip()
        self.downloads.mkdir()
        (self.downloads / ARCHIVE).write_bytes(make_zip_bytes(VALUE_MEMBER, "older"))
        (self.extracted / FOLDER).mkdir(parents=True)
        (self.extracted / FOLDER / VALUE_MEMBER).write_text("loaded")

    def _versions(self) -> tuple[str | None, str | None]:
        """Read the versions of the zip and of the extracted folder, as in ``Change.leaves``."""
        archive = self.downloads / ARCHIVE
        zipped = None
        if archive.exists():
            with zipfile.ZipFile(archive) as contents:
                zipped = contents.read(VALUE_MEMBER).decode()
        member = self.extracted / FOLDER / VALUE_MEMBER
        return zipped, member.read_text() if member.exists() else None

    def _files(self) -> dict[str, bytes | None]:
        """Read everything under the test's root by path. A folder has no bytes."""
        return {
            str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
            for path in self.root.rglob("*")
        }

    def _download_is_refused(self, *_args, **_kwargs) -> None:
        with self.assertRaisesMessage(CommandError, self._in_use()):
            self._download()

    def _wait_until_free(self) -> None:
        """Wait until the HCAD files are no longer in use. Fail after 10 seconds."""
        deadline = time.monotonic() + 10
        while True:
            try:
                with sole_download(self.downloads):
                    return
            except DownloadInProgress:
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.01)

    def test_a_change_stops_at_once_while_the_files_are_in_use(self):
        for name, change in CHANGES.items():
            with self.subTest(change=name), self.serving():
                self._start_with_older_files()
                before = self._files()
                report = Mock()

                with sole_download(self.downloads), self.assertRaises(CommandError) as raised:
                    change.run(report)

                self.assertEqual(str(raised.exception), self._in_use())
                report.assert_not_called()
                self.assertEqual(self.requested, [])
                self.assertEqual(self._files(), before)

                change.run(report)

                self.assertEqual(self._versions(), change.leaves)

    def test_a_change_that_stops_at_once_creates_no_folder(self):
        for name, change in CHANGES.items():
            with self.subTest(change=name), self.serving():
                self._start_empty()
                self.downloads.mkdir()

                with sole_download(self.downloads), self.assertRaises(CommandError):
                    change.run(Mock())

                self.assertEqual(self._files(), {"downloads": None})

    def test_a_download_hcad_that_stops_at_once_creates_no_folder(self):
        self.downloads.mkdir()

        with sole_download(self.downloads):
            self._download_is_refused()

        self.assertEqual(self._files(), {"downloads": None})

    def test_download_hcad_stops_at_once_from_the_start_to_the_end_of_a_change(self):
        for name, change in CHANGES.items():
            with self.subTest(change=name), self.serving():
                self._start_with_older_files()
                report = Mock(side_effect=self._download_is_refused)

                change.run(report)

                self.assertGreater(report.call_count, 1)
                self.assertEqual(self._versions(), change.leaves)

                self._download()

                self.assertIn("Done.", self.output.getvalue())

    def test_download_hcad_stops_at_once_while_etl_pipeline_writes_a_zip(self):
        posted = self._post_newer_zip()
        part_way, go_on = threading.Event(), threading.Event()

        with (
            self.serving(),
            _zips_stop_part_way(part_way, go_on),
            ThreadPoolExecutor(1) as thread,
        ):
            first = thread.submit(CHANGES["etl_pipeline download"].run, Mock())
            try:
                self.assertTrue(part_way.wait(30))
                self._download_is_refused()
            finally:
                go_on.set()
            first.result(30)

        self.assertEqual(
            {path.name: path.read_bytes() for path in self.downloads.iterdir()}, {ARCHIVE: posted}
        )

    def test_an_interrupted_download_stops_the_others_until_its_threads_end(self):
        """A second Ctrl-C ends the wait for the threads, but the threads go on writing."""
        posted = self._post_newer_zip()
        fork = multiprocessing.get_context("fork")
        part_way, ended, go_on = fork.Event(), fork.Event(), fork.Event()
        with self.serving(), _zips_stop_part_way(part_way, go_on):
            first = fork.Process(target=_download_until_interrupted, args=(ended,))
            first.start()
        try:
            self.assertTrue(part_way.wait(30))
            # A Ctrl-C just as a wait starts can go unnoticed until the wait ends, so repeat it.
            while first.is_alive() and not ended.is_set():
                os.kill(first.pid, signal.SIGINT)
                ended.wait(1)

            self._download_is_refused()
            with self.assertRaisesMessage(CommandError, self._in_use()):
                CHANGES["etl_pipeline cleanup --downloads"].run(Mock())
        finally:
            go_on.set()
            first.join(30)

        self.assertEqual(first.exitcode, 0)
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.downloads.iterdir()}, {ARCHIVE: posted}
        )
        self._download()
        self.assertIn("Done.", self.output.getvalue())

    def test_an_interrupted_change_stops_the_others_only_until_its_threads_end(self):
        """Its process can live on, as ``manage.py shell`` does, and start the next change."""
        for name, change in CHANGES.items():
            with self.subTest(change=name), self.serving():
                self._start_with_older_files()
                ends = [threading.Event(), threading.Event()]
                threads = [threading.Thread(target=end.wait, args=(30,)) for end in ends]

                def leave_threads_running(*_args, threads=threads, **_kwargs):
                    for thread in threads:
                        thread.start()
                    raise KeyboardInterrupt

                for end in ends:
                    self.addCleanup(end.set)
                with self.assertRaises(KeyboardInterrupt):
                    change.run(Mock(side_effect=leave_threads_running))

                for end, thread in zip(ends, threads, strict=True):
                    with self.assertRaisesMessage(CommandError, self._in_use()):
                        change.run(Mock())
                    end.set()
                    thread.join(30)

                self._wait_until_free()
                change.run(Mock())

                self.assertEqual(self._versions(), change.leaves)

    def test_a_change_that_failed_does_not_stop_the_next(self):
        # A thread that ran before the change is not one that it left running.
        done = threading.Event()
        self.addCleanup(done.set)
        threading.Thread(target=done.wait, daemon=True).start()
        for name, change in CHANGES.items():
            for failure in (ConnectionError, KeyboardInterrupt):
                with self.subTest(change=name, failure=failure), self.serving():
                    self._start_with_older_files()
                    with self.assertRaises(failure):
                        change.run(Mock(side_effect=failure))

                    change.run(Mock())

                    self.assertEqual(self._versions(), change.leaves)

    def test_a_missing_download_folder_is_created(self):
        for name, versions in {
            "etl_pipeline download": ("newer", None),
            "etl_pipeline cleanup --downloads": (None, None),
        }.items():
            with self.subTest(change=name), self.serving():
                self._start_empty()
                self._post_newer_zip()

                CHANGES[name].run(Mock())

                self.assertTrue(self.downloads.is_dir())
                self.assertEqual(self._versions(), versions)

    def test_status_list_and_an_import_run_while_the_files_are_in_use(self):
        self.downloads.mkdir()
        (self.downloads / "Real_acct_owner.zip").write_bytes(
            make_zip_bytes(
                "real_acct.txt", "acct\tyr\tstate_class\ttot_appr_val\nP100\t2026\tA1\t250000\n"
            )
        )
        printed = {}
        for arguments in (
            ("status", "--json"),
            ("list",),
            ("run", "--skip-download", "--scope", "property-only", "--year", "2026"),
        ):
            output = io.StringIO()
            with self.serving(), sole_download(self.downloads):
                call_command("etl_pipeline", *arguments, stdout=output)
            printed[arguments[0]] = output.getvalue()

        downloaded = [
            source["name"]
            for source in json.loads(printed["status"])["sources"]
            if source["downloaded"]
        ]
        self.assertEqual(downloaded, ["Real Account Owner"])
        self.assertIn("Real_acct_owner.zip", printed["list"])
        # The normal end of a property-only import: its candidate is held for review.
        self.assertEqual(ImportOperation.objects.get().status, "blocked")
        self.assertEqual(self.requested, [])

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
            self.assertEqual(str(error), self._in_use())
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
        self._download_is_refused()
        for name, change in CHANGES.items():
            with (
                self.subTest(change=name),
                self.serving(),
                self.assertRaisesMessage(CommandError, self._in_use()),
            ):
                change.run(Mock())

        os.kill(killed.pid, signal.SIGKILL)
        killed.join(15)

        self._download()
        self.assertIn("Done.", self.output.getvalue())
        self.assertEqual(
            sorted(path.name for path in self.downloads.iterdir()),
            sorted(f"{name}.zip" for name in (FOLDER, *OTHER_FOLDERS)),
        )
