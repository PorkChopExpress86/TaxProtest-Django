"""The Brazoria history import loads every account, and keeps one year unpacked at a time (#728)."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from counties.brazoria.management.commands.import_brazoria_assessment_history import Command
from counties.brazoria.models import BrazoriaHistoricalCoverage, PropertyAccount
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import edit_member, entity_info_line, write_cad_archive
from counties.brazoria.tests.test_pages import SUBJECT, seed_report_ready
from counties.common.import_writers import FencedWriter
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_shared_route_characterization import page_history_rows

HISTORY = "import_brazoria_assessment_history"
COMMAND = f"counties.brazoria.management.commands.{HISTORY}"
ENTITIES = "APPRAISAL_ENTITY_INFO.TXT"


class HistoryYearsTestCase(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp

    def stage(self, year: int, *, assessed: int = 300000) -> Path:
        archive = self.downloads / f"brazoria_certified_{year}.zip"
        return write_cad_archive(archive, year=year, identities=(SUBJECT,), assessed=assessed)

    def load(self, first: int, last: int, *flags: str) -> ImportOperation:
        years = ("--start-year", str(first), "--end-year", str(last))
        call_command(HISTORY, *years, "--skip-download", *flags, stdout=StringIO())
        return ImportOperation.objects.latest("started_at")


class EveryAccountTests(HistoryYearsTestCase):
    def test_a_home_published_after_the_import_has_its_earlier_year_in_its_report(self):
        self.stage(2024, assessed=123456)
        self.assertFalse(PropertyAccount.objects.exists())

        operation = self.load(2024, 2024)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(operation.evidence["rows_by_year"], {"2024": 1})
        seed_report_ready()
        report = self.client.get(reverse("brazoria_protest_analysis", args=[SUBJECT]))
        years = {year: cells for year, *cells in page_history_rows(report)}
        self.assertIn("$123,456", years["2024"])


class UnpackedFilesTests(HistoryYearsTestCase):
    """What is unpacked as each year's turn comes, and when the import has ended.

    2021 and 2025 load. 2022 is refused, the file of 2023 is no zip, and 2024
    has no zip.
    """

    def setUp(self):
        super().setUp()
        self.zips = [self.stage(year) for year in (2021, 2022, 2023, 2025)]
        edit_member(self.zips[1], ENTITIES, lambda _: [entity_info_line(SUBJECT, 2020)])
        self.zips[2].write_bytes(b"not a zip")
        #: The years that were unpacked as the import began to unpack another one.
        self.unpacked_before: dict[str, set[str]] = {}

    def load_all(self, *flags: str) -> ImportOperation:
        extract = Command._extract

        def watched(command, archive, extract_dir, *, dry_run):
            self.unpacked_before[extract_dir.name] = self.years_in(extract_dir.parent)
            extract(command, archive, extract_dir, dry_run=dry_run)

        with patch.object(Command, "_extract", new=watched):
            return self.load(2021, 2025, *flags)

    @staticmethod
    def years_in(folder: Path) -> set[str]:
        return {path.name for path in folder.iterdir()} if folder.exists() else set()

    def copy_of(self, operation: ImportOperation) -> Path:
        return self.extracted / ".imports" / str(operation.pk)

    def assert_outcomes(self, operation: ImportOperation) -> None:
        self.assertEqual(
            dict(BrazoriaHistoricalCoverage.objects.values_list("tax_year", "failure_category")),
            {
                2021: "",
                2022: "entity_info_year_mismatch",
                2023: "source_extract_failed",
                2024: "source_unavailable",
                2025: "",
            },
        )
        self.assertEqual(operation.evidence["rows_by_year"], {"2021": 1, "2025": 1})

    def test_each_year_is_removed_before_the_next_is_unpacked(self):
        zips = [path.read_bytes() for path in self.zips]

        operation = self.load_all()

        self.assert_outcomes(operation)
        nothing: set[str] = set()
        self.assertEqual(
            self.unpacked_before, dict.fromkeys(("2021", "2022", "2023", "2025"), nothing)
        )
        self.assertEqual(self.years_in(self.copy_of(operation)), nothing)
        kept = self.downloads / ".imports" / str(operation.pk)
        self.assertEqual([path.read_bytes() for path in self.zips], zips)
        self.assertEqual([(kept / path.name).read_bytes() for path in self.zips], zips)

    def test_a_dry_run_removes_each_year_before_the_next_too(self):
        operation = self.load_all("--dry-run")

        self.assertEqual(
            self.unpacked_before, dict.fromkeys(("2021", "2022", "2023", "2025"), set())
        )
        self.assertFalse(self.copy_of(operation).exists())
        self.assertFalse(AssessmentHistory.objects.exists())

    def test_keep_extracted_keeps_all_but_a_failed_extraction(self):
        operation = self.load_all("--keep-extracted")

        self.assert_outcomes(operation)
        self.assertEqual(
            self.unpacked_before,
            {"2021": set(), "2022": {"2021"}, "2023": {"2021", "2022"}, "2025": {"2021", "2022"}},
        )
        self.assertEqual(self.years_in(self.copy_of(operation)), {"2021", "2022", "2025"})

    def test_skip_extract_removes_nothing(self):
        kept = self.load_all("--keep-extracted")
        years = {"2021", "2022", "2025"}

        self.load_all("--skip-extract", "--dry-run")
        self.assertEqual(self.years_in(self.copy_of(kept)), years)

        operation = self.load_all("--skip-extract")
        self.assertEqual(self.years_in(self.copy_of(operation)), years)

    def test_files_that_an_earlier_import_unpacked_go_with_a_year_that_has_no_zip(self):
        by_hand = self.extracted / "2024"
        by_hand.mkdir()
        (by_hand / "left.txt").write_text("kept by hand")

        operation = self.load(2024, 2024)

        self.assertEqual(operation.warnings, ["History 2024: source_unavailable"])
        self.assertEqual(self.years_in(self.copy_of(operation)), set())
        self.assertTrue((by_hand / "left.txt").is_file())

    def test_an_error_removes_the_year_s_files_and_stays_the_error_of_the_import(self):
        for flags, left in (((), set()), (("--keep-extracted",), {"2025"})):
            for function in ("examine", "settle"):
                with (
                    self.subTest(flags=flags, function=function),
                    patch(f"{COMMAND}.{function}", side_effect=ValueError("unexpected")),
                ):
                    with self.assertRaisesMessage(ValueError, "unexpected"):
                        self.load(2025, 2025, *flags)

                    failed = ImportOperation.objects.latest("started_at")
                    self.assertEqual((failed.status, failed.errors), ("failed", ["unexpected"]))
                    self.assertEqual(self.years_in(self.copy_of(failed)), left)

    def test_an_import_that_lost_the_county_writer_removes_the_year_s_files_too(self):
        def lose_the_writer(*args, **options):
            CountyWriter.objects.filter(county="brazoria").update(operation=None, backend_pid=None)
            raise FencedWriter("has been fenced")

        with (
            patch(f"{COMMAND}.settle", new=lose_the_writer),
            self.assertRaisesMessage(FencedWriter, "has been fenced"),
        ):
            self.load(2021, 2021)

        failed = ImportOperation.objects.latest("started_at")
        self.assertEqual(self.years_in(self.copy_of(failed)), set())

    def test_files_that_cannot_be_removed_after_an_error_are_a_warning(self):
        with (
            patch(f"{COMMAND}.examine", side_effect=ValueError("unexpected")),
            patch(f"{COMMAND}.shutil.rmtree", side_effect=OSError("disk busy")),
            self.assertRaisesMessage(ValueError, "unexpected"),
        ):
            self.load(2021, 2021)

        failed = ImportOperation.objects.latest("started_at")
        folder = self.copy_of(failed) / "2021"
        self.assertEqual(failed.errors, ["unexpected"])
        self.assertEqual(failed.warnings, [f"Failed-import cleanup failed for {folder}: disk busy"])
