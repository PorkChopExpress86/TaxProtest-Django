"""A requested year loads only that year's own HCAD files and rows (#304).

Each case runs the real ``import_assessment_history`` against a fake HCAD site that serves
the archives a test posts and answers 404 for the rest. Every value differs between years, so
a loaded value names the year it came from.
"""

from __future__ import annotations

import io
import shutil
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import override_settings

from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.assessment_history import SourceYearError
from counties.harris.etl_pipeline import HarrisImportRequest, HarrisPreview, run_harris_import
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_download_extract_boundaries import _FakeAdapter
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.test_assessment_history_sources import (
    HEARING,
    HEARING_MEMBER,
    REAL_ACCOUNT,
    REAL_MEMBER,
    HistorySourcesTestCase,
)

#: Two accounts' certified values, and the final hearing values, by the year they belong to.
CERTIFIED = {2024: (400, 440), 2025: (450, 490), 2026: (500, 550), 2027: (600, 660)}
#: ACCT1's hearing value. ``HEARONLY`` has the same one and is in no real-account file.
HEARD = {2024: 70, 2025: 90, 2026: 95, 2027: 97}


def certified(year: int) -> dict[str, Decimal]:
    first, second = CERTIFIED[year]
    return {"ACCT1": Decimal(first), "ACCT2": Decimal(second)}


def heard(year: int) -> dict[str, Decimal]:
    value = Decimal(HEARD[year])
    return {**certified(year), "ACCT1": value, "HEARONLY": value}


def real_accounts(*years: int) -> str:
    """Return a real-account file holding each given year's own rows."""
    rows = [
        f"{account}\t{year}\t{value}\n"
        for year in years
        for account, value in certified(year).items()
    ]
    return "".join(["acct\tyr\tassessed_val\n", *rows])


def hearings(*years: int) -> str:
    """Return a hearing file holding each given year's own rows.

    The appraised value is always 1 lower, so a test sees which of the two was stored.
    """
    rows = [
        f"{account}\t{year}\t{HEARD[year] - 1}\t{HEARD[year]}\n"
        for year in years
        for account in ("ACCT1", "HEARONLY")
    ]
    return "".join(["acct\tTax_Year\tFinal_Appraised_Value\tFinal_Market_Value\n", *rows])


class HcadSite:
    """A fake HCAD site for a test case: it serves ``site`` and answers 404 for the rest."""

    def setUp(self):
        super().setUp()
        #: What the site answers for a URL: archive bytes, or an HTTP status.
        self.site: dict[str, bytes | int] = {}
        self.requested: list[str] = []

    def url(self, year: int, source_id: HcadSourceId) -> str:
        return DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).get_url(year)

    @contextmanager
    def serving(self) -> Iterator[None]:
        """Answer every download from ``site`` and record the URLs requested, in order."""

        def answer(request, *, verify):
            self.requested.append(request.url)
            posted = self.site.get(request.url, 404)
            return (posted, {}, b"") if isinstance(posted, int) else (200, {}, posted)

        def session(_manager):
            offline = requests.Session()
            offline.mount("https://", _FakeAdapter(answer))
            return offline

        module = "counties.harris.etl_pipeline.download"
        with (
            patch(f"{module}.DownloadManager._create_session", session),
            patch(f"{module}.time.sleep"),
        ):
            yield


class HcadSiteTestCase(HcadSite, HistorySourcesTestCase):
    def post(self, year: int, source_id: HcadSourceId, text: str) -> None:
        archive = io.BytesIO()
        member = REAL_MEMBER if source_id is REAL_ACCOUNT else HEARING_MEMBER
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
            contents.writestr(member, text)
        self.site[self.url(year, source_id)] = archive.getvalue()

    def post_real_accounts(self, *years: int) -> None:
        for year in years:
            self.post(year, REAL_ACCOUNT, real_accounts(year))

    def post_hearings(self, *years: int) -> None:
        for year in years:
            self.post(year, HEARING, hearings(year))

    def download_and_import(
        self, *flags: str, start: int = 2026, end: int = 2026
    ) -> ImportOperation:
        output = StringIO()
        try:
            with self.serving():
                call_command(
                    "import_assessment_history",
                    *flags,
                    start_year=start,
                    end_year=end,
                    download_root=str(self.download_root),
                    extract_root=str(self.extract_root),
                    stdout=output,
                )
        finally:
            self.output = output.getvalue()
            self.operation = ImportOperation.objects.first()
        return self.operation

    def loaded_years(self) -> set[int]:
        return set(
            AssessmentHistory.objects.filter(county="harris").values_list("tax_year", flat=True)
        )


class UnpostedHearingFileTests(HcadSiteTestCase):
    def test_a_year_whose_hearing_file_is_not_posted_loads_its_certified_values(self):
        self.post_real_accounts(2025, 2026)
        self.post_hearings(2025)

        for start in (2026, 2025):
            with self.subTest(start=start):
                self.use_new_roots()

                operation = self.download_and_import(start=start)

                self.assertEqual(self.values(2026), certified(2026))
                self.assertEqual(self.loaded_years(), set(range(start, 2027)))
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                self.assertEqual(operation.evidence["years_without_hearing_file"], [2026])
                self.assertIn("No hearing file for 2026", self.output)
                self.assertNotIn("No hearing file for 2025", self.output)
        self.assertEqual(self.values(2025), heard(2025))

    def test_a_hearing_download_that_fails_any_other_way_is_not_called_unposted(self):
        self.post_real_accounts(2026)
        self.site[self.url(2026, HEARING)] = 503

        operation = self.download_and_import()

        self.assertEqual(self.values(), certified(2026))
        self.assertEqual(operation.evidence["years_without_hearing_file"], [])
        self.assertNotIn("No hearing file", self.output)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn(
            "Hearing Files for 2026 could not be downloaded and no earlier archive can be used; "
            "importing the year without hearing values",
            operation.warnings,
        )

    def test_without_downloading_a_year_with_no_hearing_file_is_still_named(self):
        self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2026))

        self.run_import()

        self.assertEqual(self.operation.evidence["years_without_hearing_file"], [2026])

    def test_a_hearing_file_placed_with_no_zip_is_not_called_missing(self):
        for folder, member, text in (
            ("Real_acct_owner", REAL_MEMBER, real_accounts(2026)),
            ("Hearing_files", HEARING_MEMBER, hearings(2026)),
        ):
            placed = self.extract_root / "2026" / folder / member
            placed.parent.mkdir(parents=True)
            placed.write_text(text, encoding="utf-8")

        operation = self.run_import("--skip-extract")

        self.assertEqual(self.values(), heard(2026))
        self.assertEqual(operation.evidence["years_without_hearing_file"], [])

    def test_only_the_requested_years_own_files_are_requested(self):
        self.post_real_accounts(2026)
        self.post_hearings(2025)

        self.download_and_import()

        self.assertEqual(
            set(self.requested),
            {self.url(2026, REAL_ACCOUNT), self.url(2026, HEARING)},
        )


class LostHearingFileTests(HcadSiteTestCase):
    """A hearing download that fails never costs a stored year its hearing values (#313)."""

    SKIPPED = (
        "Hearing Files for 2025 could not be downloaded and no earlier archive can be used; "
        "skipped 2025 and left its stored rows as they were"
    )

    def setUp(self):
        super().setUp()
        self.post_real_accounts(2024, 2025, 2026)
        self.post_hearings(2024, 2025, 2026)
        self.download_and_import(start=2025, end=2025)
        self.assertEqual(self.values(2025), heard(2025))
        self.post(2025, REAL_ACCOUNT, real_accounts(2025).replace("490", "491"))
        self.site[self.url(2025, HEARING)] = 503

    def lose_the_downloaded_zip(self) -> None:
        shutil.rmtree(self.download_root / ".imports" / str(self.operation.pk))

    def test_a_stored_year_is_skipped_and_the_others_load(self):
        self.lose_the_downloaded_zip()

        operation = self.download_and_import(start=2024)

        self.assertEqual(self.values(2024), heard(2024))
        self.assertEqual(self.values(2025), heard(2025))
        self.assertEqual(self.values(2026), heard(2026))
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn(self.SKIPPED, operation.warnings)
        self.assertEqual(operation.evidence["rows_by_tax_year"], {"2024": 3, "2026": 3})
        self.assertEqual(operation.evidence["years_processed"], 2)
        self.assertEqual(
            {source["selected_year"] for source in operation.evidence["sources"]}, {2024, 2026}
        )

    def test_the_only_requested_year_is_left_alone(self):
        self.lose_the_downloaded_zip()
        stored = list(AssessmentHistory.objects.values())

        operation = self.download_and_import(start=2025, end=2025)

        self.assertEqual(list(AssessmentHistory.objects.values()), stored)
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn(self.SKIPPED, operation.warnings)

    def test_rows_of_another_year_or_county_do_not_make_a_year_stored(self):
        self.lose_the_downloaded_zip()
        AssessmentHistory.objects.filter(account_number="ACCT1").update(tax_year=2023)
        AssessmentHistory.objects.filter(tax_year=2025).update(county="brazos")

        operation = self.download_and_import(start=2025, end=2025)

        self.assertEqual(self.values(2025), certified(2025) | {"ACCT2": Decimal("491")})
        self.assertNotIn(self.SKIPPED, operation.warnings)

    def test_an_earlier_zip_is_still_used(self):
        operation = self.download_and_import(start=2025, end=2025)

        self.assertEqual(self.values(2025), heard(2025) | {"ACCT2": Decimal("491")})
        self.assertNotIn(self.SKIPPED, operation.warnings)

    def test_an_earlier_zip_that_cannot_be_read_does_not_cost_the_stored_values(self):
        self.lose_the_downloaded_zip()
        self.write_archive(2025, HEARING, HEARING_MEMBER, "").write_bytes(b"not a zip")

        operation = self.download_and_import(start=2025, end=2025)

        self.assertEqual(self.values(2025), heard(2025))
        self.assertIn(self.SKIPPED, operation.warnings)
        self.assertTrue(
            [text for text in operation.warnings if "could not be extracted from" in text]
        )
        self.assertFalse(
            [text for text in operation.warnings if "importing the year without" in text]
        )

    def test_a_damaged_earlier_zip_does_not_cost_the_stored_values_after_a_404(self):
        self.lose_the_downloaded_zip()
        self.site[self.url(2025, HEARING)] = 404
        self.write_archive(2025, HEARING, HEARING_MEMBER, "").write_bytes(b"not a zip")

        operation = self.download_and_import(start=2025, end=2025)

        self.assertEqual(self.values(2025), heard(2025))
        self.assertNotIn(self.SKIPPED, operation.warnings)
        self.assertEqual(operation.evidence["years_without_hearing_file"], [])
        self.assertEqual(operation.status, "completed_with_warnings")

    def hearing_warnings(self) -> list[str]:
        return [text for text in self.operation.warnings if "Hearing Files for 2025" in text]

    def test_an_earlier_zip_without_the_hearing_file_does_not_cost_the_stored_values(self):
        without_the_file = (
            "Hearing Files for 2025 could not be read from {used}, which holds no "
            "arb_hearings_real.txt at its top level; "
            "skipped 2025 and left its stored rows as they were"
        )
        for answer, warning in ((503, self.SKIPPED), (404, without_the_file)):
            with self.subTest(answer=answer):
                self.lose_the_downloaded_zip()
                self.site[self.url(2025, HEARING)] = answer
                self.write_archive(2025, HEARING, f"2025/{HEARING_MEMBER}", hearings(2025))

                operation = self.download_and_import(start=2025, end=2025)

                self.assertEqual(self.values(2025), heard(2025))
                self.assertEqual(operation.status, "completed_with_warnings")
                used = self.download_root / ".imports" / str(operation.pk) / "2025"
                self.assertEqual(
                    self.hearing_warnings(), [warning.format(used=used / "Hearing_files.zip")]
                )
                self.assertEqual(operation.evidence["years_without_hearing_file"], [])

    def test_a_download_that_brings_a_damaged_zip_does_not_cost_the_stored_values(self):
        self.site[self.url(2025, HEARING)] = b"not a zip"

        operation = self.download_and_import(start=2024)

        self.assertEqual(self.values(2025), heard(2025))
        self.assertEqual(self.values(2024), heard(2024))
        self.assertEqual(self.values(2026), heard(2026))
        self.assertEqual(operation.status, "completed_with_warnings")


class RepeatedImportTests(HcadSiteTestCase):
    def test_a_second_default_import_has_nothing_to_warn_about(self):
        self.post_real_accounts(2026)
        self.post_hearings(2026)

        for _ in range(3):
            operation = self.download_and_import()

            self.assertEqual(self.values(), heard(2026))
            self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_download_folder_that_someone_removed_still_warns(self):
        self.post_real_accounts(2026)
        first = self.download_and_import()
        shutil.rmtree(self.download_root / ".imports" / str(first.pk))

        operation = self.download_and_import()

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            [f"Retained sources of {first.pk} are unavailable; copied the base root"],
        )


class UnpostedRealAccountFileTests(HcadSiteTestCase):
    def store_row(self, year: int) -> None:
        AssessmentHistory.objects.create(
            county="harris", account_number="STORED", tax_year=year, assessed_value=Decimal("1")
        )

    def assert_import_fails(self, year: int, **years: int) -> None:
        with self.assertRaisesMessage(
            CommandError, f"Failed to download Real Account Owner for {year}"
        ):
            self.download_and_import(**years)
        self.assertEqual(self.operation.status, "failed")

    def test_the_newest_requested_year_is_skipped_and_keeps_its_stored_rows(self):
        self.post_real_accounts(2025, 2026)
        self.post_hearings(2025, 2026)
        self.store_row(2026)
        self.store_row(2027)

        operation = self.download_and_import(start=2025, end=2027)

        self.assertEqual(self.values(2025), heard(2025))
        self.assertEqual(self.values(2026), heard(2026))
        self.assertEqual(self.values(2027), {"STORED": Decimal("1")})
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            [
                "Real Account Owner for 2027 is not posted yet; "
                "skipped 2027 and left its stored rows as they were"
            ],
        )
        self.assertEqual(operation.evidence["years_processed"], 2)
        self.assertEqual(operation.evidence["years_without_hearing_file"], [])

    def test_a_skipped_years_earlier_files_are_neither_loaded_nor_recorded(self):
        self.post_real_accounts(2026)
        self.write_archive(2027, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2026))
        self.write_archive(2027, HEARING, HEARING_MEMBER, hearings(2026))

        operation = self.download_and_import(start=2026, end=2027)

        self.assertEqual(self.values(2026), certified(2026))
        self.assertEqual(self.loaded_years(), {2026})
        self.assertEqual(
            {source["selected_year"] for source in operation.evidence["sources"]}, {2026}
        )

    def test_an_earlier_year_that_is_not_posted_fails_the_import(self):
        self.post_real_accounts(2024, 2026)
        self.store_row(2024)

        self.assert_import_fails(2025, start=2024)

        self.assertEqual(self.values(2024), {"STORED": Decimal("1")})

    def test_a_single_requested_year_that_is_not_posted_fails_the_import(self):
        self.post_real_accounts(2025)

        self.assert_import_fails(2026)

        self.assertEqual(self.loaded_years(), set())
        self.assertEqual(self.operation.warnings, ["Real Account Owner for 2026 is not posted"])

    def test_a_newest_year_that_fails_any_other_way_fails_the_import(self):
        self.post_real_accounts(2025)
        self.site[self.url(2026, REAL_ACCOUNT)] = 503

        self.assert_import_fails(2026, start=2025)

        self.assertEqual(self.loaded_years(), set())
        self.assertFalse([text for text in self.operation.warnings if "not posted" in text])


class RowsOfAnotherYearTests(HcadSiteTestCase):
    """A row whose own year differs from the requested year never loads, whatever its file."""

    def write_earlier_hearings(self, text: str) -> None:
        self.write_archive(2026, HEARING, HEARING_MEMBER, text)

    def test_an_earlier_hearing_archive_loads_only_its_rows_for_the_year(self):
        self.post_real_accounts(2026)
        self.write_earlier_hearings(hearings(2025, 2026, 2025))

        operation = self.download_and_import()

        self.assertEqual(self.values(), heard(2026))
        self.assertEqual(self.loaded_years(), {2026})
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.evidence["years_without_hearing_file"], [])
        used = self.download_root / ".imports" / str(operation.pk) / "2026" / "Hearing_files.zip"
        self.assertEqual(
            operation.warnings,
            [
                "Hearing Files for 2026 could not be downloaded; "
                f"using the earlier archive {used}",
                "arb_hearings_real.txt for 2026: skipped 4 row(s) for another year (2025)",
            ],
        )

    def test_an_earlier_hearing_archive_of_another_year_leaves_the_certified_values(self):
        self.post_real_accounts(2026)
        self.write_earlier_hearings(hearings(2025))

        operation = self.download_and_import()

        self.assertEqual(self.values(), certified(2026))
        self.assertEqual(self.loaded_years(), {2026})
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertIn(
            "arb_hearings_real.txt for 2026 has no rows for 2026, only for 2025; "
            "importing the year without hearing values",
            operation.warnings,
        )

    def test_a_posted_hearing_file_with_no_rows_leaves_the_certified_values(self):
        self.post_real_accounts(2026)
        self.post(2026, HEARING, hearings())

        operation = self.download_and_import()

        self.assertEqual(self.values(), certified(2026))
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            [
                "arb_hearings_real.txt for 2026 has no rows for 2026; "
                "importing the year without hearing values"
            ],
        )

    def test_a_real_account_file_of_another_year_fails_and_names_both_years(self):
        self.post_real_accounts(2025)
        self.post(2026, REAL_ACCOUNT, real_accounts(2025))
        self.post_hearings(2026)

        with self.assertRaisesMessage(
            SourceYearError, "real_acct.txt for 2026 has no rows for 2026, only for 2025"
        ):
            self.download_and_import(start=2025)

        self.assertEqual(self.operation.status, "failed")
        self.assertEqual(self.loaded_years(), set())

    def test_the_real_account_rows_of_another_year_are_skipped_and_counted(self):
        self.post(2026, REAL_ACCOUNT, real_accounts(2024, 2026, 2025))
        self.post_hearings(2026)

        operation = self.download_and_import()

        self.assertEqual(self.values(), heard(2026))
        self.assertEqual(self.loaded_years(), {2026})
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(
            operation.warnings,
            ["real_acct.txt for 2026: skipped 4 row(s) for another year (2024, 2025)"],
        )
        self.assertEqual(operation.evidence["rows_by_tax_year"], {"2026": 3})

    def test_the_rule_holds_for_files_already_on_disk(self):
        self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2026, 2025))
        self.write_earlier_hearings(hearings(2025))
        for flags in (["--keep-extracted"], ["--skip-extract"]):
            with self.subTest(flags=flags):
                AssessmentHistory.objects.all().delete()

                operation = self.run_import(*flags)

                self.assertEqual(self.values(), certified(2026))
                self.assertEqual(self.loaded_years(), {2026})
                self.assertEqual(operation.status, "completed_with_warnings")

    def test_a_real_account_file_of_another_year_on_disk_fails(self):
        self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2025))

        with self.assertRaisesMessage(SourceYearError, "only for 2025"):
            self.run_import()

        self.assertEqual(self.loaded_years(), set())

    def test_a_row_with_no_year_of_its_own_belongs_to_the_requested_year(self):
        self.post(2026, REAL_ACCOUNT, "acct\tyr\tassessed_val\nACCT1\t\t500\nACCT2\t2026\t550\n")
        self.post(2026, HEARING, "acct\tFinal_Appraised_Value\tFinal_Market_Value\nACCT1\t94\t95\n")

        operation = self.download_and_import()

        self.assertEqual(self.values(), {"ACCT1": Decimal("95"), "ACCT2": Decimal("550")})
        self.assertEqual((operation.status, operation.warnings), ("completed", []))


class OtherCommandsStillFallBackTests(HcadSiteTestCase):
    """The exact-year rule is this command's own; the others keep the catalog's fallback."""

    def setUp(self):
        super().setUp()
        roots = override_settings(
            HCAD_DOWNLOAD_DIR=str(self.download_root), HCAD_EXTRACT_DIR=str(self.extract_root)
        )
        roots.enable()
        self.addCleanup(roots.disable)
        self.post_real_accounts(2025)
        self.real_account_requests = [
            self.url(2026, REAL_ACCOUNT),
            self.url(2025, REAL_ACCOUNT),
            self.url(2025, REAL_ACCOUNT),
        ]

    def test_etl_pipeline_download_takes_the_year_before(self):
        with self.serving():
            call_command(
                "etl_pipeline",
                "download",
                "--source",
                "Real Account Owner",
                "--year",
                "2026",
                stdout=StringIO(),
            )

        self.assertEqual(self.requested, self.real_account_requests)
        self.assertEqual(
            (self.download_root / "Real_acct_owner.zip").read_bytes(),
            self.site[self.url(2025, REAL_ACCOUNT)],
        )

    def test_a_harris_import_downloads_the_year_before_and_refuses_it(self):
        request = HarrisImportRequest(
            plan=HarrisImportPlan.from_legacy_scope("property-only"),
            data_year=2026,
            load=HarrisPreview(),
        )

        with self.serving():
            result = run_harris_import(request)

        self.assertEqual(self.requested, self.real_account_requests)
        self.assertFalse(result.success)
        self.assertIn("acquired source year 2025 differs from requested 2026", str(result.errors))
        operation = ImportOperation.objects.get(pk=result.operation_id)
        self.assertEqual(
            operation.evidence["acquired_sources"]["Real_acct_owner.zip"],
            {"source_url": self.url(2025, REAL_ACCOUNT), "source_year": 2025},
        )

    def test_load_gis_data_takes_the_current_parcels(self):
        parcels = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)
        archive = self.write_archive(2026, HcadSourceId.GIS_PARCELS, "Parcels.shp", "layer")
        self.site[parcels.fallback_url] = archive.read_bytes()
        loader = "counties.harris.management.commands.load_gis_data.load_gis_parcels"

        with self.serving(), patch(loader, return_value=3) as load:
            call_command("load_gis_data", stdout=StringIO())

        self.assertEqual(
            self.requested,
            [parcels.get_url(datetime.now().year), parcels.fallback_url, parcels.fallback_url],
        )
        self.assertEqual(Path(load.call_args.args[0]).name, "Parcels.shp")
