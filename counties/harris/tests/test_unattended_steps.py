"""The options that let the Harris downloads and the history run without a person (#692).

A first load has nobody to notice a file that was already on the disk, a file of another year, or a
year that HCAD does not have. Each option is read from the requests that a fake HCAD site receives
and from what is left on the disk or in the database.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal

import requests
from django.core.management import CommandError

from counties.common.import_source_digests import tree_digests
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.source_catalog import HcadSourceId
from counties.harris.tests.hcad_imports import (
    BUILDINGS,
    OWNERS,
    PARCELS,
    DefaultImportYearTestCase,
)
from counties.harris.tests.jur_exempt_sources import write_archive, write_folder
from counties.harris.tests.test_assessment_history_sources import HEARING, REAL_ACCOUNT
from counties.harris.tests.test_assessment_history_years import (
    HcadSiteTestCase,
    certified,
    heard,
    real_accounts,
)

RATES = HcadSourceId.REAL_JUR_EXEMPT
POSTED = datetime(2026, 7, 1, tzinfo=UTC)
FORCE = "--force-download"
CONTRADICTION = "--force-download cannot be combined with --skip-download, which downloads nothing."


class ForcedPropertyDownloadTests(DefaultImportYearTestCase):
    COMMANDS = (("import_all_data",), ("etl_pipeline", "run", "--year", "2026"))

    def setUp(self):
        super().setUp()
        os.environ["ETL_DATA_YEAR"] = "2026"
        self.publish(2026)
        self.addresses = [self.url(2026, source) for source in (OWNERS, BUILDINGS, PARCELS)]
        self.dated.update(dict.fromkeys(self.addresses, POSTED))
        self.call("import_all_data")

    def downloaded(self, *command: str) -> list[str]:
        """Run the import and return the addresses whose files it fetched, not only asked about."""
        self.requested.clear()
        self.methods.clear()
        self.call(*command)
        self.assertEqual(self.last_operation().status, "published")
        return sorted(
            url for url, method in zip(self.requested, self.methods, strict=True) if method == "GET"
        )

    def test_every_unchanged_file_is_fetched_again_only_with_the_option(self):
        for command in self.COMMANDS:
            with self.subTest(command[0]):
                self.assertEqual(self.downloaded(*command), [])
                self.assertEqual(self.downloaded(*command, FORCE), sorted(self.addresses))
                self.assertEqual(self.downloaded(*command), [])

    def test_the_option_is_refused_with_skip_download_before_an_import_starts(self):
        before = ImportOperation.objects.count()
        for command in self.COMMANDS:
            with self.subTest(command[0]):
                with self.assertRaisesMessage(CommandError, CONTRADICTION):
                    self.call(*command, FORCE, "--skip-download")

                self.assertEqual(ImportOperation.objects.count(), before)


class RatesDownloadTestCase(DefaultImportYearTestCase):
    def setUp(self):
        super().setUp()
        self.archive = self.root / "downloads" / "Real_jur_exempt.zip"
        self.folder = self.root / "extracted" / "Real_jur_exempt"
        self.archive.parent.mkdir()

    def download(self, *options: str) -> None:
        self.call(
            *("etl_pipeline", "download", "--source", "Real Jur Exempt", "--year", "2026"),
            *options,
        )


class ForcedRatesDownloadTests(RatesDownloadTestCase):
    def test_an_unchanged_file_is_fetched_again_only_with_the_option(self):
        url = self.url(2026, RATES)
        self.site[url] = write_archive(self.root / "served.zip", "newer").read_bytes()
        self.dated[url] = POSTED
        self.download()

        for options, fetched in (((), False), ((FORCE,), True), ((), False)):
            with self.subTest(options=options):
                self.methods.clear()

                self.download(*options)

                self.assertEqual("GET" in self.methods, fetched)


class ExactYearTests(RatesDownloadTestCase):
    def setUp(self):
        super().setUp()
        self.site[self.url(2025, RATES)] = write_archive(
            self.root / "served.zip", "older"
        ).read_bytes()

    def place_older_files(self) -> None:
        write_archive(self.archive, "older")
        write_folder(self.folder, "older")

    def test_a_year_that_hcad_does_not_have_fails_and_leaves_no_file_to_import(self):
        self.place_older_files()
        of_another_source = (
            self.archive.with_name("Real_acct_owner.zip"),
            self.folder.with_name("Real_acct_owner") / "real_acct.txt",
        )
        for path in of_another_source:
            path.parent.mkdir(exist_ok=True)
            path.write_text("kept", encoding="utf-8")

        with self.assertRaisesMessage(CommandError, "HCAD does not have Real Jur Exempt for 2026"):
            self.download("--exact-year")

        self.assertEqual([path.read_text() for path in of_another_source], ["kept", "kept"])
        self.assertEqual(set(self.requested), {self.url(2026, RATES)})
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.folder.exists())
        with self.assertRaisesMessage(CommandError, "Download the zip first"):
            self.call("import_hcad_jur_exempt", "--tax-year", "2026", "--all-accounts")

    def test_it_fails_the_same_way_with_no_earlier_file(self):
        with self.assertRaisesMessage(CommandError, "HCAD does not have Real Jur Exempt for 2026"):
            self.download("--exact-year")

    def test_a_download_that_fails_any_other_way_is_not_called_missing(self):
        def unreachable(_url: str) -> None:
            raise requests.ConnectionError("connection refused")

        self.place_older_files()
        before = tree_digests(self.root / "downloads"), tree_digests(self.folder)
        for failure in ("503", "connection"):
            with self.subTest(failure):
                self.site[self.url(2026, RATES)] = 503
                if failure == "connection":
                    self.during_request = unreachable
                with self.assertRaises(CommandError) as raised:
                    self.download("--exact-year")

                self.assertEqual(
                    str(raised.exception),
                    "Real Jur Exempt for 2026 could not be downloaded. Any files of it on the "
                    "disk were there before.",
                )
                after = tree_digests(self.root / "downloads"), tree_digests(self.folder)
                self.assertEqual(after, before)

    def test_the_file_of_the_year_is_downloaded(self):
        self.place_older_files()
        newer = write_archive(self.root / "served.zip", "newer").read_bytes()
        self.site[self.url(2026, RATES)] = newer

        self.download("--exact-year")

        self.assertEqual(self.archive.read_bytes(), newer)

    def test_without_the_option_the_year_before_is_taken(self):
        self.download()

        self.assertEqual(self.archive.read_bytes(), self.site[self.url(2025, RATES)])

    def test_the_option_needs_one_source(self):
        for options in ((), ("--all",)):
            with self.subTest(options=options):
                with self.assertRaisesMessage(CommandError, "--exact-year needs --source"):
                    self.call("etl_pipeline", "download", "--exact-year", *options)

                self.assertEqual(self.requested, [])


class ForcedHistoryDownloadTests(HcadSiteTestCase):
    def test_unchanged_files_are_fetched_again_only_with_the_option(self):
        self.post_real_accounts(2026)
        self.post_hearings(2026)
        self.dated.update(dict.fromkeys(self.site, POSTED))
        self.download_and_import()

        for flags, fetched in (((), 0), ((FORCE,), 2), ((), 0)):
            with self.subTest(flags=flags):
                self.methods.clear()

                self.download_and_import(*flags)

                self.assertEqual(self.methods.count("GET"), fetched)

    def test_the_option_is_refused_with_skip_download(self):
        with self.assertRaisesMessage(CommandError, CONTRADICTION):
            self.download_and_import(FORCE, "--skip-download")


class YearsNotOfferedTests(HcadSiteTestCase):
    SKIP = "--skip-years-not-offered"

    def store_row(self, year: int) -> None:
        AssessmentHistory.objects.create(
            county="harris", account_number="STORED", tax_year=year, assessed_value=Decimal("1")
        )

    def test_the_other_years_load_and_the_missing_ones_are_stored(self):
        self.post_real_accounts(2025)
        self.post_hearings(2025)
        self.store_row(2024)

        operation = self.download_and_import(self.SKIP, start=2024, end=2026)

        self.assertEqual(self.values(2025), heard(2025))
        self.assertEqual(self.values(2024), {"STORED": Decimal("1")})
        self.assertEqual(self.loaded_years(), {2024, 2025})
        self.assertEqual(operation.evidence["years_not_offered"], [2024, 2026])
        self.assertEqual(
            operation.warnings,
            [
                "Real Account Owner for 2024 is not posted; "
                "skipped 2024 and left its stored rows as they were",
                "Real Account Owner for 2026 is not posted yet; "
                "skipped 2026 and left its stored rows as they were",
            ],
        )

    def test_the_option_is_refused_with_skip_download(self):
        with self.assertRaisesMessage(CommandError, "which does not ask HCAD for any year."):
            self.download_and_import(self.SKIP, "--skip-download")

        self.assertNotIn("years_not_offered", self.operation.evidence)

    def test_no_year_is_stored_as_missing_when_all_are_offered(self):
        self.post_real_accounts(2025, 2026)

        operation = self.download_and_import(self.SKIP, start=2025)

        self.assertEqual(self.loaded_years(), {2025, 2026})
        self.assertEqual(operation.evidence["years_not_offered"], [])

    def test_without_the_option_the_evidence_has_no_new_entry(self):
        self.post_real_accounts(2025)

        operation = self.download_and_import(start=2025)

        self.assertEqual(self.loaded_years(), {2025})
        self.assertNotIn("years_not_offered", operation.evidence)

    def test_the_command_fails_when_no_year_is_offered(self):
        self.store_row(2025)
        for start, named in ((2025, "2025 to 2026"), (2026, "2026")):
            with self.subTest(start=start):
                with self.assertRaisesMessage(
                    CommandError, f"HCAD has no Real Account Owner file for {named}"
                ):
                    self.download_and_import(self.SKIP, start=start)

                self.assertEqual(self.operation.status, "failed")
                self.assertEqual(
                    self.operation.evidence["years_not_offered"], list(range(start, 2027))
                )
                self.assertEqual(self.loaded_years(), {2025})

    def test_any_other_failure_still_fails_the_command_and_leaves_the_year(self):
        def damage(year: int) -> None:
            self.site[self.url(year, REAL_ACCOUNT)] = b"not a zip"

        def unreachable(year: int) -> None:
            self.site[self.url(year, REAL_ACCOUNT)] = 503

        def another_year(year: int) -> None:
            self.post(year, REAL_ACCOUNT, real_accounts(year - 1))

        for fail in (damage, unreachable, another_year):
            with self.subTest(fail.__name__):
                self.use_new_roots()
                self.store_row(2025)
                self.site.clear()
                self.post_real_accounts(2026)
                fail(2025)

                with self.assertRaisesMessage(CommandError, "history of 2025 was not loaded"):
                    self.download_and_import(self.SKIP, start=2024)

                self.assertEqual(self.operation.status, "failed")
                self.assertEqual(self.operation.evidence["years_not_offered"], [2024])
                self.assertEqual(self.values(2026), certified(2026))
                self.assertEqual(self.values(2025), {"STORED": Decimal("1")})

    def test_a_missing_hearing_file_keeps_its_own_rule(self):
        self.post_real_accounts(2025, 2026)
        self.site[self.url(2025, HEARING)] = 503

        operation = self.download_and_import(self.SKIP, start=2025)

        self.assertEqual(self.values(2025), certified(2025))
        self.assertEqual(self.values(2026), certified(2026))
        self.assertEqual(operation.evidence["years_not_offered"], [])
        self.assertEqual(operation.evidence["years_without_hearing_file"], [2026])
