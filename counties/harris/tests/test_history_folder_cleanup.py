"""The source cleanup removes old folders of the Harris history import and keeps the newest one.

Cases run the real commands against a fake HCAD site. Before each cleanup, every import so far
ended 91 days ago.
"""

from __future__ import annotations

import csv
import shutil
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError
from django.db import IntegrityError
from django.test import TestCase

from counties.common.import_source_digests import file_digest
from counties.common.models import ImportAuditEntry, ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline.row_reader import SourceLayoutError
from counties.harris.history_folders import last_good_files
from counties.harris.replacement_guard import ReplacementShrinkError
from counties.harris.source_catalog import REAL_ACCT_MEMBER_PATH
from counties.harris.tests.damaged_archives import corrupt_member
from counties.harris.tests.test_assessment_history_sources import (
    CERTIFIED,
    HEARING,
    HEARING_MEMBER,
    REAL_ZIP,
    hearing_text,
    real_account_text,
)
from counties.harris.tests.test_default_import_year import OWNERS, zipped
from counties.harris.tests.test_newest_copy_cleanup import NewestCopyCase

ERROR_PAGE = b"<html>Service unavailable</html>"
HEARING_ZIP = "Hearing_files.zip"


class HistoryFolderCleanupTests(NewestCopyCase):
    def load(self, first: int, last: int, *flags: str) -> ImportOperation:
        years = (f"--start-year={first}", f"--end-year={last}")
        self.call("import_assessment_history", *years, *flags)
        operation = self.last_operation()
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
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

    def serve_hearings(self, year: int, content: bytes | str) -> None:
        """Serve the version of the hearing file with this name, or these bytes as its zip."""
        if isinstance(content, str):
            content = zipped({HEARING_MEMBER: hearing_text(year, content)})
        self.site[self.url(year, HEARING)] = content

    def try_to_load(self, first: int, last: int, *flags: str) -> ImportOperation:
        """Import years of which some may not load, and return how that went."""
        try:
            self.call(
                "import_assessment_history", f"--start-year={first}", f"--end-year={last}", *flags
            )
        except (CommandError, IntegrityError, ReplacementShrinkError, SourceLayoutError, csv.Error):
            pass
        return self.last_operation()

    def start_again(self) -> None:
        """Leave no import, file or row of an earlier subtest."""
        ImportAuditEntry.objects.all().delete()
        ImportOperation.objects.all().delete()
        AssessmentHistory.objects.all().delete()
        for name in ("downloads", "extracted"):
            shutil.rmtree(self.root / name / "assessment_history", ignore_errors=True)

    def base_zip(self, year: int) -> Path:
        path = self.root / "downloads" / "assessment_history" / str(year) / REAL_ZIP
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def assert_stays(self, operation: ImportOperation, stays: bool) -> None:
        self.assertEqual([path.exists() for path in self.folders(operation)], [stays, False])

    def test_the_last_good_hearing_zip_stays_until_a_newer_good_one_was_loaded(self):
        unusable = {
            "error page": ERROR_PAGE,
            "without the file": zipped({"other.txt": "acct\n1\n"}),
            "of another year": zipped({HEARING_MEMBER: hearing_text(2023, "older")}),
            "without a column": zipped({HEARING_MEMBER: "acct\tTax_Year\nACCT1\t2024\n"}),
        }
        for name, content in unusable.items():
            with self.subTest(name):
                self.start_again()
                self.serve(2024, "older")
                self.serve(2025, "newer")
                # First with no rows stored, so that the import records the unusable zip too.
                self.serve_hearings(2024, content)
                first = self.try_to_load(2024, 2024)
                self.serve_hearings(2024, "older")
                good = self.load(2024, 2024)
                good_zip = self.site[self.url(2024, HEARING)]
                self.serve_hearings(2024, content)
                self.try_to_load(2024, 2024)
                newest = self.load(2025, 2025)

                self.clean_up()

                self.assert_stays(first, False)
                self.assert_stays(newest, True)
                kept = self.folders(good)[0].parent.glob(f"*/2024/{HEARING_ZIP}")
                self.assertIn(good_zip, [p.read_bytes() for p in kept])

                self.serve_hearings(2024, "newer")
                self.load(2024, 2024)
                self.clean_up()

                self.assert_stays(good, False)

    def test_a_folder_that_inherited_the_last_good_hearing_zip_stays(self):
        self.root.joinpath("downloads").mkdir(exist_ok=True)
        real = self.root / "downloads" / "real_history"
        real.mkdir()
        (self.root / "downloads" / "assessment_history").symlink_to(real)
        self.serve(2024, "older")
        self.serve(2025, "newer")
        self.serve_hearings(2024, "older")
        first, heir = self.load(2024, 2024), self.load(2025, 2025)
        self.clean_up()
        self.assert_stays(first, False)
        self.serve_hearings(2024, ERROR_PAGE)
        self.try_to_load(2024, 2024)
        shown = "\n".join(self.call("show_import_sources", "--county", "harris"))
        self.assertIn(str(self.folders(heir)[0]), shown)
        self.assertNotIn("No cleanup removes this folder", shown)

        self.clean_up()

        self.assertTrue((self.folders(heir)[0] / "2024" / HEARING_ZIP).is_file())

    def test_the_only_zip_of_a_year_stays_when_the_newest_folder_lacks_it(self):
        for imported in (True, False):
            with self.subTest(imported=imported):
                self.start_again()
                self.serve(2024, "newer")
                base = self.base_zip(2024)
                base.write_bytes(zipped({"real_acct.txt": real_account_text(2024, "older")}))
                self.serve(2025, "newer")
                only = self.load(2024, 2024) if imported else self.load(2025, 2025)
                base.unlink()
                newest = self.load(2025, 2025)
                self.assertFalse((self.folders(newest)[0] / "2024" / REAL_ZIP).exists())

                self.clean_up()

                self.assertTrue((self.folders(only)[0] / "2024" / REAL_ZIP).is_file())

    def test_a_zip_that_no_import_can_load_replaces_nothing(self):
        self.serve(2024, "older")
        self.serve(2025, "newer")
        good = self.load(2024, 2024)
        self.base_zip(2024).write_bytes(zipped({"real_acct.txt": "acct\tyr\nACCT1\t2024\n"}))
        failed = self.try_to_load(2024, 2024, "--skip-download")
        self.assertEqual(failed.status, "failed")
        self.load(2025, 2025)

        self.clean_up()

        self.assertTrue((self.folders(good)[0] / "2024" / REAL_ZIP).is_file())
        self.assertFalse(self.folders(failed)[0].exists())

    def test_a_zip_that_the_import_refused_replaces_nothing(self):
        """The refused zip gets into the newest folder, because its year is then skipped."""
        row = real_account_text(2024, "newer").splitlines()
        full = "\n".join([row[0], *(f"ACCT{n}\t2024\t1" for n in range(6))])
        for name, text in {
            "far fewer rows": "\n".join([row[0], "ACCT0\t2024\t1"]),
            "an account twice": "\n".join([row[0], *["ACCT0\t2024\t1"] * 6]),
            "an endless line": f"{full}\n{'x' * 200_000}",
        }.items():
            with self.subTest(name):
                self.start_again()
                self.site[self.url(2024, OWNERS)] = zipped({"real_acct.txt": full})
                self.site.pop(self.url(2024, HEARING), None)
                good = self.load(2024, 2024)
                self.site[self.url(2024, OWNERS)] = zipped({"real_acct.txt": text})
                refused = self.try_to_load(2024, 2024)
                self.assertEqual(refused.status, "failed")
                self.serve_hearings(2024, ERROR_PAGE)
                newest = self.try_to_load(2024, 2024)
                self.assertEqual(newest.status, "completed_with_warnings")

                self.clean_up()

                self.assertTrue((self.folders(good)[0] / "2024" / REAL_ZIP).is_file())

    def test_the_hearing_zip_of_an_import_that_failed_stays_when_it_is_the_only_one(self):
        self.serve_hearings(2024, "older")
        self.site[self.url(2024, OWNERS)] = ERROR_PAGE
        failed = self.try_to_load(2024, 2024)
        self.assertEqual(failed.status, "failed")
        self.serve(2025, "newer")
        self.load(2025, 2025)

        self.clean_up()

        self.assertTrue((self.folders(failed)[0] / "2024" / HEARING_ZIP).is_file())

    def test_a_zip_that_was_damaged_on_disk_replaces_nothing(self):
        self.serve(2024, "older")
        good, newest = self.load(2024, 2024), self.load(2024, 2024)
        (self.folders(newest)[0] / "2024" / REAL_ZIP).write_bytes(b"")

        self.clean_up()

        self.assertTrue((self.folders(good)[0] / "2024" / REAL_ZIP).is_file())

    def test_a_zip_that_cannot_be_read_from_the_disk_is_not_given_up(self):
        self.serve(2024, "older")
        old = self.load(2024, 2024)
        self.serve(2024, "newer")
        self.load(2024, 2024)
        opened = zipfile.ZipFile

        def fail_for_the_old_one(path, *arguments):
            if str(old.pk) in str(path):
                raise OSError("Input/output error")
            return opened(path, *arguments)

        # The newest is damaged, so what the old one holds matters.
        (self.folders(self.last_operation())[0] / "2024" / REAL_ZIP).write_bytes(b"")
        with patch("counties.harris.history_folders.zipfile.ZipFile", fail_for_the_old_one):
            self.clean_up()

        self.assertTrue(self.folders(old)[0].exists())

    def test_text_goes_when_a_good_zip_of_it_is_kept(self):
        for year in (2024, 2026):
            self.serve(year, "older")
        self.site.pop(self.url(2025, OWNERS), None)
        failed = self.try_to_load(2024, 2026)
        self.assertEqual(failed.status, "failed")
        self.assertTrue((self.folders(failed)[1] / "2024" / REAL_ACCT_MEMBER_PATH).is_file())
        self.serve(2025, "older")
        mixed = self.load(2024, 2024, "--keep-extracted")
        self.load(2024, 2026)
        self.load(2025, 2025, "--keep-extracted")

        self.clean_up()

        self.assertEqual([path.exists() for path in self.folders(failed)], [False] * 2)
        self.assertEqual([path.exists() for path in self.folders(mixed)], [False] * 2)

    def test_text_that_has_no_zip_stays(self):
        self.serve(2025, "newer")
        text = self.root / "extracted" / "assessment_history" / "2024" / REAL_ACCT_MEMBER_PATH
        text.parent.mkdir(parents=True)
        text.write_text(real_account_text(2024, "older"))
        flags = ("--skip-download", "--skip-extract", "--keep-extracted")
        by_hand = self.load(2024, 2024, *flags)
        shutil.rmtree(text.parents[1])
        self.load(2025, 2025, "--keep-extracted")

        self.clean_up()

        self.assertTrue((self.folders(by_hand)[1] / "2024" / REAL_ACCT_MEMBER_PATH).is_file())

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


class LastGoodFilesTests(TestCase):
    """Which files are named for one year, by what each of the four folders holds."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old = (root / "old-zips", root / "old-texts")
        self.newest = (root / "new-zips", root / "new-texts")

    def zip_in(self, folders: tuple[Path, Path], version: str = "older", **members: str) -> Path:
        path = folders[0] / "2024" / REAL_ZIP
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zipped(members or {"real_acct.txt": real_account_text(2024, version)}))
        return path

    def text_in(self, folders: tuple[Path, Path], version: str = "older") -> Path:
        path = folders[1] / "2024" / REAL_ACCT_MEMBER_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(real_account_text(2024, version))
        return path

    def record(self, path: Path, *, text: bool = True, year: int = 2024, **changes) -> None:
        """Store an import that loaded the file, or one that differs from that by ``changes``."""
        files = [path, *([Path("/x/real_acct.txt")] if text else [])]
        evidence = {
            "committed": True,
            "sources": [
                {
                    "path": str(file),
                    "sha256": file_digest(file) if file.exists() else "0",
                    "selected_year": year,
                }
                for file in files
            ],
        }
        fields = {"county": "harris", "intent": "assessment_history", "evidence": evidence}
        evidence.update(changes.pop("evidence", {}))
        ImportOperation.objects.create(**fields | changes)

    def assert_named(self, *files: Path) -> None:
        self.assertEqual(last_good_files(self.old, self.newest), list(files))

    def test_a_zip_is_named_until_an_import_has_loaded_the_newest(self):
        old, new = self.zip_in(self.old), self.zip_in(self.newest, "newer")
        self.assertEqual(last_good_files(self.old, (None, None)), [old])
        self.assert_named(old)
        stored_long_ago = {"sources": [{"path": str(new), "sha256": file_digest(new)}]}
        for name, record in {
            "it recorded no year": {"evidence": stored_long_ago},
            "it recorded no files": {"evidence": {"sources": None}},
            "it stored no rows": {"evidence": {"committed": False}},
            "it had no text from the zip": {"text": False},
            "it loaded it for another year": {"year": 2023},
            "another county": {"county": "brazos"},
            "another kind of import": {"intent": "annual"},
        }.items():
            with self.subTest(name):
                self.record(new, **record)
                self.assert_named(old)
        self.record(new)
        self.assert_named()

    def test_a_loaded_zip_that_changed_or_cannot_be_read_replaces_nothing(self):
        old, new = self.zip_in(self.old), self.zip_in(self.newest, "newer")
        self.record(new)
        with patch("counties.harris.history_folders.file_digest", side_effect=OSError("disk")):
            self.assert_named(old)
        self.zip_in(self.newest, "older", **{"real_acct.txt": real_account_text(2024, "newer") * 2})
        self.assert_named(old)

    def test_which_old_zip_is_not_worth_keeping(self):
        header = "acct\tyr\tassessed_val\n"
        for name, members in {
            "an endless line": {"real_acct.txt": "x" * 200_000},
            "an endless line after the header": {"real_acct.txt": header + "x" * 200_000},
            "no rows": {"real_acct.txt": header},
            "rows without an account": {"real_acct.txt": f"{header} \t2024\t1\n"},
            "rows of another year": {"real_acct.txt": real_account_text(2023, "older")},
            "no such file": {"owners.txt": "acct\n1\n"},
        }.items():
            with self.subTest(name):
                self.zip_in(self.old, **members)
                self.assert_named()
        corrupt_member(self.zip_in(self.old), "real_acct.txt")
        self.assert_named()

    def test_an_old_zip_with_odd_names_is_kept(self):
        """The import loads each of these."""
        text = real_account_text(2024, "older")
        for members in (
            {"./real_acct.txt": text},
            {"real_acct.txt": text, "..": "x"},
            {"real_acct.txt": text, "docs": "x", "docs/readme.txt": "x"},
        ):
            with self.subTest(list(members)):
                self.assert_named(self.zip_in(self.old, **members))

    def test_an_identical_file_is_not_named(self):
        self.zip_in(self.old)
        self.zip_in(self.newest)
        self.assert_named()
        shutil.rmtree(self.old[0])
        shutil.rmtree(self.newest[0])
        self.text_in(self.old)
        self.text_in(self.newest)
        self.assert_named()

    def test_text_is_named_only_when_nothing_else_has_it(self):
        text = self.text_in(self.old)
        self.assert_named(text)
        with patch.object(Path, "open", side_effect=OSError("disk")):
            self.assert_named(text)
        self.assert_named(text)
        old = self.zip_in(self.old)
        self.assert_named(old)
        old.unlink()
        new = self.zip_in(self.newest, "newer")
        self.assert_named(text)
        self.record(new)
        self.assert_named()
        new.unlink()
        new = self.text_in(self.newest, "newer")
        self.assert_named(text)
        self.record(new)
        self.assert_named()
        new.unlink()
        text.write_text("acct\n1\n")
        self.assert_named()
