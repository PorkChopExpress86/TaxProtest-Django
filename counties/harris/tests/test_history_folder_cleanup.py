"""The source cleanup removes old folders of the Harris history import and keeps the newest one.

Cases run the real commands against a fake HCAD site. Before each cleanup, every import so far
ended 91 days ago.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from django.core.management import CommandError

from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.tests.test_assessment_history_sources import (
    CERTIFIED,
    REAL_ZIP,
    real_account_text,
)
from counties.harris.tests.test_default_import_year import OWNERS, zipped
from counties.harris.tests.test_newest_copy_cleanup import NewestCopyCase


class HistoryFolderCleanupTests(NewestCopyCase):
    def load(self, first: int, last: int, *flags: str) -> ImportOperation:
        years = (f"--start-year={first}", f"--end-year={last}")
        self.call("import_assessment_history", *years, *flags)
        operation = self.last_operation()
        self.assertEqual(operation.status, "completed")
        self.assertTrue(operation.evidence["sources"])
        return operation

    def serve(self, year: int, version: str) -> None:
        self.site[self.url(year, OWNERS)] = zipped(
            {"real_acct.txt": real_account_text(year, version)}
        )

    def folders(self, operation: ImportOperation) -> list[Path]:
        return [
            self.root / name / "assessment_history" / ".imports" / str(operation.pk)
            for name in ("downloads", "extracted")
        ]

    def values(self, year: int) -> list[Decimal]:
        rows = AssessmentHistory.objects.filter(county="harris", tax_year=year)
        return list(rows.order_by("account_number").values_list("assessed_value", flat=True))

    def test_the_newest_folder_can_load_every_year_again_without_the_older_ones(self):
        self.serve(2024, "older")
        self.serve(2025, "newer")
        old = [self.load(2024, 2024), self.load(2024, 2024, "--keep-extracted")]
        newest = self.load(2025, 2025, "--keep-extracted")
        self.site.clear()
        with self.assertRaises(CommandError):
            self.call("import_assessment_history", "--start-year=2023", "--end-year=2023")
        failed = self.last_operation()
        stored = {year: self.values(year) for year in (2024, 2025)}
        self.assertEqual(stored[2024], [Decimal(value) for value in CERTIFIED["older"]])

        self.clean_up()

        for operation in (*old, failed):
            self.assertEqual([path.exists() for path in self.folders(operation)], [False] * 2)
        self.assertEqual([path.exists() for path in self.folders(newest)], [True] * 2)
        self.assertEqual(
            sorted(path.parent.name for path in self.folders(newest)[0].rglob(REAL_ZIP)),
            ["2024", "2025"],
        )
        (entry,) = old[1].audit_entries.all()
        self.assertEqual(entry.kind, "working_source_cleanup")
        self.assertEqual(
            [item["result"] for item in entry.evidence["working_sources"]], ["removed"] * 2
        )
        evidence = old[1].evidence
        old[1].refresh_from_db()
        self.assertEqual(old[1].evidence, evidence, "What it loaded stays on record.")
        AssessmentHistory.objects.all().delete()
        again = self.load(2024, 2025, "--skip-download")
        self.assertEqual(again.warnings, [])
        self.assertEqual({year: self.values(year) for year in stored}, stored)

    def test_the_command_says_so(self):
        self.serve(2024, "older")
        old, newest = self.load(2024, 2024), self.load(2024, 2024)

        output = "\n".join(self.call("show_import_sources", "--county", "harris"))

        for operation in (old, newest):
            self.assertIn(str(self.folders(operation)[0]), output)
        self.assertNotIn("No cleanup removes this folder", output)

    def test_a_folder_that_an_option_named_stays(self):
        self.serve(2024, "older")
        elsewhere = [self.root / "downloads" / "other", self.root / "elsewhere"]
        for folder in elsewhere:
            folder.mkdir(parents=True)
        roots = (f"--download-root={elsewhere[0]}", f"--extract-root={elsewhere[1]}")
        old = self.load(2024, 2024, "--keep-extracted", *roots)
        self.load(2024, 2024, "--keep-extracted", *roots)

        self.clean_up()

        for folder in elsewhere:
            self.assertTrue((folder / ".imports" / str(old.pk)).is_dir(), folder)
