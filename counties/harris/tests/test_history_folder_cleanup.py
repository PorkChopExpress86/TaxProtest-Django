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
    HEARD,
    HEARING,
    HEARING_MEMBER,
    REAL_ZIP,
    hearing_text,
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

    def test_the_last_good_hearing_zip_stays_until_a_newer_good_one_was_loaded(self):
        self.serve(2024, "older")
        hearings = self.url(2024, HEARING)
        self.site[hearings] = zipped({HEARING_MEMBER: hearing_text(2024, "older")})
        good = self.load(2024, 2024)
        stored = self.values(2024)
        self.assertEqual(stored[0], Decimal(HEARD["older"]))
        self.site[hearings] = b"<html>Service unavailable</html>"
        self.call("import_assessment_history", "--start-year=2024", "--end-year=2024")
        self.assertIn("Hearing Files for 2024 could not be", self.last_operation().warnings[0])
        self.serve(2025, "newer")
        self.load(2025, 2025)  # Its folder has the broken zip too.

        self.clean_up()

        self.assertEqual(self.values(2024), stored)
        self.assertTrue((self.folders(good)[0] / "2024" / "Hearing_files.zip").is_file())

        self.site[hearings] = zipped({HEARING_MEMBER: hearing_text(2024, "newer")})
        self.load(2024, 2024)
        self.clean_up()

        self.assertFalse(self.folders(good)[0].exists())

    def test_a_folder_that_inherited_the_last_good_hearing_zip_stays(self):
        self.serve(2024, "older")
        self.serve(2025, "newer")
        hearings = self.url(2024, HEARING)
        self.site[hearings] = zipped({HEARING_MEMBER: hearing_text(2024, "older")})
        first, heir = self.load(2024, 2024), self.load(2025, 2025)
        self.clean_up()
        self.assertFalse(self.folders(first)[0].exists())
        self.site[hearings] = b"<html>Service unavailable</html>"
        self.call("import_assessment_history", "--start-year=2024", "--end-year=2024")

        self.clean_up()

        self.assertTrue((self.folders(heir)[0] / "2024" / "Hearing_files.zip").is_file())

    def test_the_only_zip_of_a_year_stays_when_the_newest_folder_lacks_it(self):
        self.serve(2024, "newer")
        base = self.root / "downloads" / "assessment_history" / "2024" / REAL_ZIP
        base.parent.mkdir(parents=True)
        base.write_bytes(zipped({"real_acct.txt": real_account_text(2024, "older")}))
        only = self.load(2024, 2024)
        base.unlink()
        self.serve(2025, "newer")
        newest = self.load(2025, 2025)
        self.assertFalse((self.folders(newest)[0] / "2024" / REAL_ZIP).exists())

        self.clean_up()

        self.assertTrue((self.folders(only)[0] / "2024" / REAL_ZIP).is_file())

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
