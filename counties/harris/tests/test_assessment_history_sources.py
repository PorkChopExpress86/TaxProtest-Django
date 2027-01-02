"""Which files ``import_assessment_history`` loads when its archives change between imports.

Each case runs the real command on synthetic archives. Account 1 has a hearing value and
account 2 does not, and every value differs between the older and the newer archives, so a
loaded value names the archive it came from.
"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from counties.common.import_source_digests import tree_digests
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline.tests.test_download_extract_boundaries import _FakeAdapter
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.damaged_archives import (
    break_checksum,
    corrupt_member,
    encrypt_member,
    garble_member_name,
    mislabel_as_zstandard,
    misplace_member,
    recompress_and_corrupt,
    use_unsupported_compression,
)

REAL_ACCOUNT = HcadSourceId.REAL_ACCOUNT_OWNER
HEARING = HcadSourceId.HEARING_FILES
REAL_MEMBER = "real_acct.txt"
REAL_ZIP = "Real_acct_owner.zip"
HEARING_MEMBER = "arb_hearings_real.txt"

OLDER = "older"
NEWER = "newer"
CERTIFIED = {OLDER: ("100000", "200000"), NEWER: ("110000", "220000")}
HEARD = {OLDER: "90000", NEWER: "95000"}


def real_account_text(year: int, version: str) -> str:
    first, second = CERTIFIED[version]
    return f"acct\tyr\tassessed_val\nACCT1\t{year}\t{first}\nACCT2\t{year}\t{second}\n"


def hearing_text(year: int, version: str) -> str:
    header = "acct\tTax_Year\tFinal_Appraised_Value\tFinal_Market_Value\n"
    return f"{header}ACCT1\t{year}\t1\t{HEARD[version]}\n"


def certified(version: str) -> dict[str, Decimal]:
    first, second = CERTIFIED[version]
    return {"ACCT1": Decimal(first), "ACCT2": Decimal(second)}


def heard(version: str) -> dict[str, Decimal]:
    return {**certified(version), "ACCT1": Decimal(HEARD[version])}


def not_a_zip(archive: Path) -> None:
    archive.write_text("<html>Service unavailable</html>", encoding="utf-8")


def wrong_checksum(archive: Path) -> None:
    break_checksum(archive, HEARING_MEMBER)


def corrupt(archive: Path) -> None:
    corrupt_member(archive, HEARING_MEMBER)


def corrupt_lzma(archive: Path) -> None:
    recompress_and_corrupt(archive, HEARING_MEMBER)


def corrupt_zstandard(archive: Path) -> None:
    mislabel_as_zstandard(archive, HEARING_MEMBER)


def garbled_name(archive: Path) -> None:
    garble_member_name(archive, HEARING_MEMBER)


def encrypted(archive: Path) -> None:
    encrypt_member(archive, HEARING_MEMBER)


def unsupported_compression(archive: Path) -> None:
    use_unsupported_compression(archive, HEARING_MEMBER)


def misplaced(archive: Path) -> None:
    misplace_member(archive, HEARING_MEMBER)


def zero_bytes(archive: Path) -> None:
    archive.write_bytes(b"")


def deleted(archive: Path) -> None:
    archive.unlink()


#: Every way an archive that is present cannot be read.
UNREADABLE = (
    not_a_zip,
    wrong_checksum,
    corrupt,
    corrupt_lzma,
    corrupt_zstandard,
    encrypted,
    unsupported_compression,
    garbled_name,
    misplaced,
    zero_bytes,
)


class HistorySourcesTestCase(TestCase):
    def setUp(self):
        self.use_new_roots()

    def use_new_roots(self) -> None:
        """Start from empty source folders and no loaded rows, as each subtest needs."""
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        logs = override_settings(HCAD_LOG_DIR=str(root / "logs"))
        logs.enable()
        self.addCleanup(logs.disable)
        self.download_root = root / "download"
        self.extract_root = root / "extract"
        self.download_root.mkdir()
        self.extract_root.mkdir()
        AssessmentHistory.objects.all().delete()

    def archive_path(self, year: int, source_id: HcadSourceId) -> Path:
        filename = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename
        return self.download_root / str(year) / filename

    def write_archive(self, year: int, source_id: HcadSourceId, member: str, text: str) -> Path:
        path = self.archive_path(year, source_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(member, text)
        return path

    def write_real_accounts(self, year: int, version: str) -> Path:
        return self.write_archive(year, REAL_ACCOUNT, REAL_MEMBER, real_account_text(year, version))

    def write_hearings(self, year: int, version: str) -> Path:
        return self.write_archive(year, HEARING, HEARING_MEMBER, hearing_text(year, version))

    def run_import(self, *flags: str, start: int = 2026, end: int = 2026) -> ImportOperation:
        """Run the command on the archives already downloaded and return its operation."""
        try:
            call_command(
                "import_assessment_history",
                *flags,
                start_year=start,
                end_year=end,
                skip_download=True,
                download_root=str(self.download_root),
                extract_root=str(self.extract_root),
            )
        finally:
            self.operation = ImportOperation.objects.first()
        return self.operation

    def values(self, year: int = 2026) -> dict[str, Decimal]:
        return dict(
            AssessmentHistory.objects.filter(county="harris", tax_year=year).values_list(
                "account_number", "assessed_value"
            )
        )

    def source_names(self) -> list[str]:
        """Name the files of every loaded year; an import that skipped each year has none."""
        sources = self.operation.evidence.get("sources", [])
        return sorted(Path(source["path"]).name for source in sources)


class ReplacedArchiveTests(HistorySourcesTestCase):
    """Without ``--skip-extract``, only files extracted from the current archives load."""

    def test_an_unusable_hearing_archive_never_loads_an_older_hearing_value(self):
        for damage in (not_a_zip, wrong_checksum, zero_bytes, deleted):
            with self.subTest(damage=damage.__name__):
                self.use_new_roots()
                self.write_real_accounts(2026, OLDER)
                self.write_hearings(2026, OLDER)
                self.run_import("--keep-extracted")
                self.assertEqual(self.values(), heard(OLDER))

                self.write_real_accounts(2026, NEWER)
                damage(self.write_hearings(2026, NEWER))
                self.run_import()

                # A damaged archive keeps the stored rows; with none, the certified values load.
                kept = damage is not deleted
                self.assertEqual(self.values(), heard(OLDER) if kept else certified(NEWER))
                self.assertEqual(self.source_names(), [] if kept else [REAL_ZIP, REAL_MEMBER])

    def test_older_files_in_the_base_extract_directory_never_load(self):
        for damage in (not_a_zip, wrong_checksum, zero_bytes, deleted):
            with self.subTest(damage=damage.__name__):
                self.use_new_roots()
                placed = self.extract_root / "2026" / "Hearing_files" / HEARING_MEMBER
                placed.parent.mkdir(parents=True)
                placed.write_text(hearing_text(2026, OLDER), encoding="utf-8")
                before = tree_digests(self.extract_root)
                self.write_real_accounts(2026, NEWER)
                damage(self.write_hearings(2026, NEWER))

                for _ in range(2):
                    AssessmentHistory.objects.all().delete()
                    self.run_import()

                    self.assertEqual(self.values(), certified(NEWER))
                    self.assertNotIn(HEARING_MEMBER, self.source_names())
                self.assertEqual(tree_digests(self.extract_root), before)

    def test_each_year_loads_only_its_own_current_hearing_archive(self):
        years = (2024, 2025, 2026)
        for year in years:
            self.write_real_accounts(year, OLDER)
            self.write_hearings(year, OLDER)
        self.run_import("--keep-extracted", start=2024)

        for year in years:
            self.write_real_accounts(year, NEWER)
            self.write_hearings(year, NEWER)
        not_a_zip(self.archive_path(2025, HEARING))
        deleted(self.archive_path(2026, HEARING))
        self.run_import(start=2024)

        self.assertEqual(self.values(2024), heard(NEWER))
        self.assertEqual(self.values(2025), heard(OLDER))
        self.assertEqual(self.values(2026), certified(NEWER))

    def test_an_unusable_real_account_archive_fails_and_keeps_the_loaded_rows(self):
        for damage in (deleted, zero_bytes, not_a_zip):
            with self.subTest(damage=damage.__name__):
                self.use_new_roots()
                archive = self.write_real_accounts(2026, OLDER)
                self.run_import("--keep-extracted")
                # The older files hold the loaded values, so change the rows to see a reload.
                AssessmentHistory.objects.update(assessed_value=Decimal("1"))
                damage(archive)

                with self.assertRaisesMessage(
                    CommandError, "Failed to extract Real Account Owner for 2026"
                ):
                    self.run_import()

                self.assertEqual(self.operation.status, "failed")
                self.assertEqual(self.values(), {"ACCT1": Decimal("1"), "ACCT2": Decimal("1")})

    def test_an_older_folder_that_cannot_be_removed_fails_the_import(self):
        self.write_real_accounts(2026, OLDER)
        archive = self.write_hearings(2026, OLDER)
        self.run_import("--keep-extracted")
        AssessmentHistory.objects.update(assessed_value=Decimal("1"))
        deleted(archive)
        remove = shutil.rmtree

        def refuse_hearings(path, *args, **kwargs):
            if Path(path).name == "Hearing_files":
                raise PermissionError(f"in use: {path}")
            remove(path, *args, **kwargs)

        with (
            patch("counties.harris.etl_pipeline.extract.shutil.rmtree", refuse_hearings),
            self.assertRaisesMessage(PermissionError, "in use"),
        ):
            self.run_import("--keep-extracted")

        self.assertEqual(self.operation.status, "failed")
        self.assertEqual(self.values(), {"ACCT1": Decimal("1"), "ACCT2": Decimal("1")})

    def test_a_replaced_hearing_archive_loads_its_own_values(self):
        self.write_real_accounts(2026, OLDER)
        self.write_hearings(2026, OLDER)
        self.run_import("--keep-extracted")

        self.write_real_accounts(2026, NEWER)
        self.write_hearings(2026, NEWER)
        self.run_import()

        self.assertEqual(self.values(), heard(NEWER))

    def test_an_unchanged_archive_is_not_extracted_again(self):
        self.write_real_accounts(2026, OLDER)
        self.write_hearings(2026, OLDER)
        extracted_at = []
        for _ in range(2):
            operation = self.run_import("--keep-extracted")
            working = self.extract_root / ".imports" / str(operation.pk) / "2026"
            extracted_at.append(
                (working / "Hearing_files" / HEARING_MEMBER).stat().st_mtime_ns,
            )

        self.assertEqual(self.values(), heard(OLDER))
        # A copy of the earlier extract keeps its modification time; extracting again does not.
        self.assertEqual(extracted_at[0], extracted_at[1])

    def test_a_year_that_never_had_a_hearing_archive_completes_without_warnings(self):
        self.write_real_accounts(2026, NEWER)

        self.run_import()

        self.assertEqual(self.values(), certified(NEWER))
        self.assertEqual((self.operation.status, self.operation.warnings), ("completed", []))


class SkipExtractTests(HistorySourcesTestCase):
    """With ``--skip-extract``, extracted files load only if they came from the archive present."""

    def extract_older(self, *, hearings: bool = True) -> None:
        self.write_real_accounts(2026, OLDER)
        if hearings:
            self.write_hearings(2026, OLDER)
        self.run_import("--keep-extracted")

    def assert_refused(self, source_name: str, source_id: HcadSourceId, **years: int) -> str:
        """Import with ``--skip-extract``, expect a refusal, and return its message."""
        AssessmentHistory.objects.update(assessed_value=Decimal("1"))
        rows = AssessmentHistory.objects.filter(county="harris", tax_year=2026)
        loaded = rows.count()

        with self.assertRaises(CommandError) as refused:
            self.run_import("--skip-extract", **years)

        message = str(refused.exception)
        filename = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename
        working = self.download_root / ".imports" / str(self.operation.pk) / "2026"
        self.assertIn(f"{source_name} for 2026", message)
        self.assertIn(str(working / filename), message)
        self.assertEqual((self.operation.status, self.operation.errors), ("failed", [message]))
        self.assertEqual(rows.filter(assessed_value=Decimal("1")).count(), loaded)
        return message

    def test_a_replaced_archive_is_refused(self):
        for source_name, source_id in (
            ("Real Account Owner", REAL_ACCOUNT),
            ("Hearing Files", HEARING),
        ):
            with self.subTest(source=source_name):
                self.use_new_roots()
                self.extract_older()
                if source_id is REAL_ACCOUNT:
                    self.write_real_accounts(2026, NEWER)
                else:
                    self.write_hearings(2026, NEWER)

                message = self.assert_refused(source_name, source_id)

                self.assertIn("without --skip-extract", message)

    def test_an_unreadable_hearing_archive_is_refused(self):
        for damage in UNREADABLE:
            with self.subTest(damage=damage.__name__):
                self.use_new_roots()
                self.extract_older()
                damage(self.write_hearings(2026, OLDER))

                message = self.assert_refused("Hearing Files", HEARING)

                # Importing without the option would drop the year's hearing values.
                self.assertNotIn("without --skip-extract", message)
                # The operator's own copy, not this operation's, is the one to replace.
                self.assertIn(f"readable copy at {self.archive_path(2026, HEARING)},", message)
                self.write_hearings(2026, OLDER)
                self.run_import("--skip-extract")
                self.assertEqual(self.values(), heard(OLDER))

    def test_a_hearing_archive_that_was_never_extracted_is_refused(self):
        self.extract_older(hearings=False)
        self.write_hearings(2026, OLDER)

        self.assert_refused("Hearing Files", HEARING)

    def test_a_hearing_file_that_its_archive_does_not_hold_is_refused(self):
        self.extract_older()
        self.write_archive(2026, HEARING, "readme.txt", "no hearings this year")

        self.assert_refused("Hearing Files", HEARING)

    def test_one_mismatched_year_is_refused_and_the_others_load(self):
        for year in (2025, 2026):
            self.write_real_accounts(year, OLDER)
        self.run_import("--keep-extracted", start=2025)
        self.write_real_accounts(2026, NEWER)

        self.assert_refused("Real Account Owner", REAL_ACCOUNT, start=2025)

        self.assertEqual(self.values(2025), certified(OLDER))
        self.assertEqual(self.values(2026), {"ACCT1": Decimal("1"), "ACCT2": Decimal("1")})

    def test_files_that_match_their_archives_load(self):
        self.extract_older()
        AssessmentHistory.objects.update(assessed_value=Decimal("1"))

        self.run_import("--skip-extract")

        self.assertEqual(self.values(), heard(OLDER))
        self.assertEqual((self.operation.status, self.operation.warnings), ("completed", []))

    def test_files_with_no_archive_beside_them_load(self):
        year_root = self.extract_root / "2026"
        for folder, member, text in (
            ("Real_acct_owner", REAL_MEMBER, real_account_text(2026, OLDER)),
            ("Hearing_files", HEARING_MEMBER, hearing_text(2026, OLDER)),
        ):
            (year_root / folder).mkdir(parents=True)
            (year_root / folder / member).write_text(text, encoding="utf-8")

        self.run_import("--skip-extract")

        self.assertEqual(self.values(), heard(OLDER))

    def test_an_unchanged_archive_whose_hearing_member_is_not_read_loads_with_a_warning(self):
        # The importer reads only the exact name at the top of the folder.
        for member in (f"2026/{HEARING_MEMBER}", HEARING_MEMBER.upper()):
            with self.subTest(member=member):
                self.use_new_roots()
                self.write_real_accounts(2026, OLDER)
                self.write_archive(2026, HEARING, member, hearing_text(2026, OLDER))
                self.run_import("--keep-extracted")

                self.run_import("--skip-extract")

                self.assertEqual(self.operation.status, "completed_with_warnings")
                self.assertEqual(self.values(), certified(OLDER))


class FailedHearingDownloadTests(HistorySourcesTestCase):
    """A hearing download that fails falls back to the year's last downloaded archive."""

    def setUp(self):
        super().setUp()
        self.write_real_accounts(2026, OLDER)
        self.hearings = self.write_hearings(2026, OLDER)
        self.served = self.write_real_accounts(2026, NEWER).read_bytes()

    def download_and_import(self, *flags: str) -> ImportOperation:
        """Import while the site serves the real accounts and answers 404 for the hearings."""

        def serve(request, *, verify):
            if request.url.endswith("/Real_acct_owner.zip"):
                return 200, {}, self.served
            return 404, {}, b""

        def session(_manager):
            offline = requests.Session()
            offline.mount("https://", _FakeAdapter(serve))
            return offline

        with (
            patch("counties.harris.etl_pipeline.download.DownloadManager._create_session", session),
            patch("counties.harris.etl_pipeline.download.time.sleep"),
        ):
            call_command(
                "import_assessment_history",
                *flags,
                start_year=2026,
                end_year=2026,
                download_root=str(self.download_root),
                extract_root=str(self.extract_root),
            )
        self.operation = ImportOperation.objects.first()
        return self.operation

    def earlier_archive_warnings(self) -> list[str]:
        return [text for text in self.operation.warnings if "earlier archive" in text]

    def test_the_operation_names_the_earlier_archive_it_used(self):
        operation = self.download_and_import()

        self.assertEqual(self.values(), heard(NEWER) | {"ACCT1": Decimal(HEARD[OLDER])})
        self.assertEqual(operation.status, "completed_with_warnings")
        used = self.download_root / ".imports" / str(operation.pk) / "2026" / "Hearing_files.zip"
        self.assertEqual(
            self.earlier_archive_warnings(),
            [
                "Hearing Files for 2026 could not be downloaded; "
                f"using the earlier archive {used}"
            ],
        )

    def test_an_earlier_archive_that_was_not_used_is_not_named(self):
        def without_hearings(_archive: Path) -> None:
            self.write_archive(2026, HEARING, "readme.txt", "no hearings")

        for damage in (not_a_zip, wrong_checksum, zero_bytes, deleted, without_hearings):
            with self.subTest(damage=damage.__name__):
                AssessmentHistory.objects.all().delete()
                self.write_hearings(2026, OLDER)
                damage(self.hearings)

                self.download_and_import()

                self.assertEqual(self.values(), certified(NEWER))
                self.assertEqual(self.earlier_archive_warnings(), [])

    def test_a_hearing_file_placed_with_no_archive_is_not_called_an_earlier_archive(self):
        deleted(self.hearings)
        self.write_real_accounts(2026, OLDER)
        self.run_import("--keep-extracted")
        year_root = self.extract_root / "2026"
        for folder, member, text in (
            ("Real_acct_owner", REAL_MEMBER, real_account_text(2026, NEWER)),
            ("Hearing_files", HEARING_MEMBER, hearing_text(2026, NEWER)),
        ):
            (year_root / folder).mkdir(parents=True)
            (year_root / folder / member).write_text(text, encoding="utf-8")

        self.download_and_import("--skip-extract")

        self.assertEqual(self.values(), heard(NEWER))
        self.assertEqual(self.earlier_archive_warnings(), [])


class DamagedArchiveTests(HistorySourcesTestCase):
    """One year's damaged archive is handled, whatever ``zipfile`` raises for it (#276)."""

    def test_a_damaged_hearing_archive_costs_only_its_own_hearing_values(self):
        for damage in UNREADABLE:
            for damaged, good in ((2025, 2026), (2026, 2025)):
                with self.subTest(damage=damage.__name__, damaged=damaged):
                    self.use_new_roots()
                    for year in (2025, 2026):
                        self.write_real_accounts(year, NEWER)
                        self.write_hearings(year, NEWER)
                    archive = self.archive_path(damaged, HEARING)
                    damage(archive)

                    operation = self.run_import(start=2025)

                    self.assertEqual(self.values(good), heard(NEWER))
                    self.assertEqual(self.values(damaged), certified(NEWER))
                    self.assertEqual(operation.status, "completed_with_warnings")
                    used = self.download_root / ".imports" / str(operation.pk) / str(damaged)
                    self.assertIn(
                        f"Hearing Files for {damaged} could not be extracted from "
                        f"{used / archive.name}; importing the year without hearing values",
                        operation.warnings,
                    )
                    self.assertFalse(
                        [text for text in operation.warnings if f"Hearing Files for {good}" in text]
                    )

    def test_a_damaged_hearing_archive_never_costs_a_stored_year_its_hearing_values(self):
        for damage in UNREADABLE:
            for damaged, good in ((2025, 2026), (2026, 2025)):
                with self.subTest(damage=damage.__name__, damaged=damaged):
                    self.use_new_roots()
                    for year in (2025, 2026):
                        self.write_real_accounts(year, OLDER)
                        self.write_hearings(year, OLDER)
                    self.run_import("--keep-extracted", start=2025)
                    for year in (2025, 2026):
                        self.write_real_accounts(year, NEWER)
                        self.write_hearings(year, NEWER)
                    archive = self.archive_path(damaged, HEARING)
                    damage(archive)

                    operation = self.run_import(start=2025)

                    self.assertEqual(self.values(good), heard(NEWER))
                    self.assertEqual(self.values(damaged), heard(OLDER))
                    self.assertEqual(operation.status, "completed_with_warnings")
                    used = self.download_root / ".imports" / str(operation.pk) / str(damaged)
                    self.assertIn(
                        f"Hearing Files for {damaged} could not be extracted from "
                        f"{used / archive.name}; "
                        f"skipped {damaged} and left its stored rows as they were",
                        operation.warnings,
                    )
                    self.assertEqual(operation.evidence["rows_by_tax_year"], {str(good): 2})
                    self.assertEqual(
                        {source["selected_year"] for source in operation.evidence["sources"]},
                        {good},
                    )

    def test_a_damaged_real_account_archive_fails_and_names_the_archive(self):
        for damage in (corrupt_member, encrypt_member):
            with self.subTest(damage=damage.__name__):
                self.use_new_roots()
                archive = self.write_real_accounts(2026, OLDER)
                self.run_import()
                damage(archive, REAL_MEMBER)

                with self.assertRaisesMessage(
                    CommandError, "Failed to extract Real Account Owner for 2026"
                ):
                    self.run_import()

                self.assertEqual(self.operation.status, "failed")
                self.assertEqual(self.values(), certified(OLDER))
                stored = [*self.operation.warnings, *self.operation.errors]
                self.assertTrue(any(archive.name in text for text in stored), stored)


class HearingFileNotInArchiveTests(HistorySourcesTestCase):
    """A readable hearing archive without its file never replaces stored values (#324)."""

    #: The importer reads only the exact name at the top of the archive.
    MEMBERS = (f"2026/{HEARING_MEMBER}", HEARING_MEMBER.upper(), "readme.txt")

    SKIPPED = "skipped 2026 and left its stored rows as they were"
    LOADED = "importing the year without hearing values"

    def write_hearings_as(self, member: str) -> None:
        self.write_archive(2026, HEARING, member, hearing_text(2026, NEWER))

    def store_older_values(self) -> None:
        self.write_real_accounts(2026, OLDER)
        self.write_hearings(2026, OLDER)
        self.run_import("--keep-extracted")
        self.assertEqual(self.values(), heard(OLDER))

    def assert_only_warning(self, outcome: str) -> None:
        used = self.download_root / ".imports" / str(self.operation.pk) / "2026"
        self.assertEqual(self.operation.status, "completed_with_warnings")
        self.assertEqual(
            self.operation.warnings,
            [
                f"Hearing Files for 2026 could not be read from {used / 'Hearing_files.zip'}, "
                f"which holds no arb_hearings_real.txt at its top level; {outcome}"
            ],
        )

    def test_a_stored_year_is_skipped_and_keeps_its_hearing_values(self):
        for member in self.MEMBERS:
            with self.subTest(member=member):
                self.use_new_roots()
                self.store_older_values()
                self.write_real_accounts(2026, NEWER)
                self.write_hearings_as(member)

                self.run_import("--keep-extracted")

                self.assertEqual(self.values(), heard(OLDER))
                self.assert_only_warning(self.SKIPPED)

                # The files extracted by that import now match the archives beside them.
                self.run_import("--skip-extract")

                self.assertEqual(self.values(), heard(OLDER))
                self.assert_only_warning(self.SKIPPED)

    def test_a_year_with_no_stored_rows_loads_its_certified_values(self):
        for member in self.MEMBERS:
            with self.subTest(member=member):
                self.use_new_roots()
                self.write_real_accounts(2026, NEWER)
                self.write_hearings_as(member)

                for flag in ("--keep-extracted", "--skip-extract"):
                    AssessmentHistory.objects.all().delete()
                    self.run_import(flag)

                    self.assertEqual(self.values(), certified(NEWER))
                    self.assert_only_warning(self.LOADED)
                    # The year has a hearing archive, so it is not called a year without one.
                    self.assertEqual(self.operation.evidence["years_without_hearing_file"], [])
                    self.assertEqual(
                        self.operation.evidence["years_with_lost_hearing_file"], [2026]
                    )

    def test_another_requested_year_still_loads_its_hearing_values(self):
        for member in self.MEMBERS:
            with self.subTest(member=member):
                self.use_new_roots()
                self.store_older_values()
                for year in (2025, 2026):
                    self.write_real_accounts(year, NEWER)
                self.write_hearings(2025, NEWER)
                self.write_hearings_as(member)

                self.run_import(start=2025)

                self.assertEqual(self.values(2025), heard(NEWER))
                self.assertEqual(self.values(2026), heard(OLDER))
                self.assert_only_warning(self.SKIPPED)
