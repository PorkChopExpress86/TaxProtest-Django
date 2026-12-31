"""What the Brazos history import stores of each year that it was asked for (#693)."""

from __future__ import annotations

from unittest.mock import patch

from django.core.management import CommandError

from counties.brazos.models import BrazosHistoricalCoverage
from counties.brazos.portal import BCAD_PORTAL_URL, certified_archive_name
from counties.brazos.tests.fake_bcad import FakeBcad
from counties.brazos.tests.test_bcad_archives import BcadArchiveTestCase
from counties.brazos.tests.test_certified_export_choice import entity_export, zipped
from counties.common.models import ImportOperation

HISTORY = "import_brazos_assessment_history"


class YearOutcomeTests(BcadArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.bcad = FakeBcad()

    def offer(self, year: int, name: str = "", content: bytes | None = None) -> str:
        address = f"https://brazoscad.org/{year}{name}.zip"
        self.bcad.links[BCAD_PORTAL_URL].append((f"Download {year} Certified Data", address))
        self.bcad.files[address] = content or entity_export(year)
        return address

    def run_history(self, first: int, last: int, *flags: str) -> ImportOperation:
        years = ("--start-year", str(first), "--end-year", str(last), "--all-accounts")
        with self.bcad.online():
            self.run_command(HISTORY, *years, *flags, download=True)
        return ImportOperation.objects.latest("started_at")

    def test_each_year_has_its_outcome_beside_the_unchanged_category(self):
        self.offer(2026)
        self.offer(2025)
        self.offer(2025, "-corrected")
        self.bcad.failed_downloads[self.offer(2023)] = 503
        self.offer(2022, content=b"not a zip")
        self.offer(2021, content=entity_export(2020))
        self.offer(2020, content=zipped("layout.txt", "no entity file"))

        operation = self.run_history(2020, 2026)

        self.assertEqual(
            operation.evidence["year_outcomes"],
            {
                "2020": "failed",
                "2021": "failed",
                "2022": "failed",
                "2023": "failed",
                "2024": "not_offered",
                "2025": "offered_several_times",
                "2026": "loaded",
            },
        )
        self.assertEqual(
            dict(BrazosHistoricalCoverage.objects.values_list("tax_year", "failure_category")),
            {
                2020: "entity_info_missing",
                2021: "entity_info_year_mismatch",
                2022: "source_extract_failed",
                2023: "source_download_failed",
                2024: "source_unavailable",
                2025: "source_unavailable",
                2026: "",
            },
        )

    def test_a_loaded_year_that_is_no_longer_offered_is_not_loaded_by_this_import(self):
        self.offer(2025)
        self.offer(2026)
        self.assertEqual(
            self.run_history(2025, 2026).evidence["year_outcomes"],
            {"2025": "loaded", "2026": "loaded"},
        )
        del self.bcad.links[BCAD_PORTAL_URL][0]

        operation = self.run_history(2025, 2026)

        self.assertEqual(
            operation.evidence["year_outcomes"], {"2025": "not_offered", "2026": "loaded"}
        )
        self.assertEqual(BrazosHistoricalCoverage.objects.get(tax_year=2025).status, "available")

    def test_a_page_that_cannot_be_read_offers_nothing_for_certain(self):
        self.bcad.pages[BCAD_PORTAL_URL] = 503

        operation = self.run_history(2025, 2026)

        self.assertEqual(operation.evidence["year_outcomes"], {"2025": "failed", "2026": "failed"})

    def test_files_that_are_not_on_the_disk_are_a_failure(self):
        """The stored category is that of a year that BCAD does not offer."""
        (self.downloads / certified_archive_name(2026)).write_bytes(entity_export(2026))
        for flags in ((), ("--skip-extract",)):
            with self.subTest(flags=flags):
                operation = self.run_history(2025, 2026, "--skip-download", *flags)

                expected = {"2025": "failed", "2026": "failed" if flags else "loaded"}
                self.assertEqual(operation.evidence["year_outcomes"], expected)
                self.assertEqual(self.bcad.requests, [])
                unavailable = BrazosHistoricalCoverage.objects.get(tax_year=2025)
                self.assertEqual(unavailable.failure_category, "source_unavailable")

    def test_years_that_the_import_did_not_reach_are_a_failure(self):
        self.offer(2025)
        self.offer(2026)
        with (
            patch(f"counties.brazos.management.commands.{HISTORY}.examine", side_effect=ValueError),
            self.assertRaises(ValueError),
        ):
            self.run_history(2025, 2026)

        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.evidence["year_outcomes"], {"2025": "failed", "2026": "failed"})

    def test_a_dry_run_stores_no_outcome(self):
        self.offer(2026)

        operation = self.run_history(2025, 2026, "--dry-run")

        self.assertNotIn("year_outcomes", operation.evidence)

    def test_a_year_that_no_import_was_asked_for_has_none(self):
        self.offer(2026)
        with self.assertRaises(CommandError):
            self.run_history(2027, 2026)

        self.assertNotIn("year_outcomes", ImportOperation.objects.latest("started_at").evidence)
