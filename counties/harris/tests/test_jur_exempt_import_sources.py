"""Which files ``import_hcad_jur_exempt`` loads and leaves across a sequence of imports."""

from __future__ import annotations

import hashlib
import io
import tempfile
import zipfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_writers import FencedWriter, working_source_root
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption
from counties.harris.etl_pipeline.row_reader import SourceLayoutError
from counties.harris.models import BuildingDetail
from counties.harris.tests.damaged_archives import (
    break_checksum,
    corrupt_member_part_way,
    encrypt_member,
)
from counties.harris.tests.jur_exempt_sources import (
    DESCRIPTION_MEMBER,
    TAX_YEAR,
    VALUE_MEMBER,
    members,
    stored,
    whole,
    write_archive,
    write_folder,
)
from counties.harris.tests.test_default_import_year import AREAS, DefaultImportYearTestCase, zipped

COMMAND = "counties.harris.management.commands.import_hcad_jur_exempt"


def corrupt(archive: Path) -> None:
    corrupt_member_part_way(archive, VALUE_MEMBER)


def wrong_checksum(archive: Path) -> None:
    break_checksum(archive, VALUE_MEMBER)


def encrypted(archive: Path) -> None:
    encrypt_member(archive, VALUE_MEMBER)


def not_a_zip(archive: Path) -> None:
    archive.write_text("<html>Service unavailable</html>", encoding="utf-8")


def without_value_columns(archive: Path) -> None:
    write_archive(archive, "newer", without=VALUE_MEMBER)
    with zipfile.ZipFile(archive, "a") as contents:
        contents.writestr(VALUE_MEMBER, "acct\n0\n")


UNREADABLE: tuple[Callable[[Path], None], ...] = (corrupt, wrong_checksum, encrypted, not_a_zip)


class JurExemptImportSourceTests(TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        downloads, self.extracted = self.root / "downloads", self.root / "extracted"
        downloads.mkdir()
        self.extracted.mkdir()
        self.archive = downloads / "Real_jur_exempt.zip"
        self.folder = self.extracted / "Real_jur_exempt"
        settings = override_settings(HCAD_DOWNLOAD_DIR=downloads, HCAD_EXTRACT_DIR=self.extracted)
        settings.enable()
        self.addCleanup(settings.disable)

    def _import(self, **options) -> None:
        self.output = io.StringIO()
        call_command(
            "import_hcad_jur_exempt",
            tax_year=TAX_YEAR,
            all_accounts=True,
            stdout=self.output,
            **options,
        )

    @staticmethod
    def _last_operation() -> ImportOperation:
        return ImportOperation.objects.latest("started_at")

    def test_an_import_loads_the_zip_that_replaced_the_one_checked_before(self):
        for earlier in ({"dry_run": True}, {"keep_extracted": True}):
            with self.subTest(earlier=earlier):
                write_archive(self.archive, "older")
                self._import(**earlier)

                write_archive(self.archive, "newer")
                self._import()

                self.assertEqual(stored(), whole("newer"))

    def test_an_unreadable_replacement_fails_the_import_and_keeps_what_is_loaded(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        for folder in (False, True):
            if folder:
                write_folder(self.folder, "older")
            for damage in UNREADABLE:
                with self.subTest(damage=damage.__name__, folder=folder):
                    write_archive(self.archive, "older")
                    self._import(dry_run=True)

                    write_archive(self.archive, "newer")
                    damage(self.archive)
                    with self.assertRaises(CommandError) as raised:
                        self._import()

                    self.assertIn(str(self.archive), str(raised.exception))
                    operation = self._last_operation()
                    self.assertEqual(operation.status, "failed")
                    self.assertNotIn("source_archive", operation.evidence)
                    self.assertEqual(list(self.extracted.glob(f".imports/{operation.pk}/*")), [])
                    self.assertEqual(stored(), whole("loaded"))

    def test_a_deleted_zip_is_not_replaced_by_the_files_checked_before(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        write_archive(self.archive, "older")
        self._import(dry_run=True)

        self.archive.unlink()
        with self.assertRaisesMessage(CommandError, "Extract directory not found"):
            self._import()

        self.assertEqual(self._last_operation().status, "failed")
        self.assertEqual(stored(), whole("loaded"))

    def test_the_zip_is_loaded_every_time_when_a_folder_exists_too(self):
        write_folder(self.folder, "older")
        write_archive(self.archive, "newer")
        before = self._folder_state()

        for attempt in ("first", "second"):
            with self.subTest(attempt=attempt):
                self._import()

                self.assertEqual(stored(), whole("newer"))
                self.assertEqual(self._folder_state(), before)

    def _folder_state(self) -> dict[str, tuple[bytes, int]]:
        return {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.folder.iterdir()
        }

    def test_a_folder_with_no_zip_loads_every_time(self):
        write_folder(self.folder, "older")
        before = self._folder_state()

        for attempt in ("first", "second"):
            with self.subTest(attempt=attempt):
                PropertyJurisdictionExemption.objects.all().delete()

                self._import()

                self.assertEqual(stored(), whole("older"))
                self.assertEqual(self._folder_state(), before)
                self.assertNotIn("source_archive", self._last_operation().evidence)

    def test_a_newer_zip_without_descriptions_does_not_borrow_the_older_ones(self):
        write_archive(self.archive, "older")
        self._import(dry_run=True)

        write_archive(self.archive, "newer", without=DESCRIPTION_MEMBER)
        self._import()

        self.assertEqual(stored(), whole("newer"))
        exemption = PropertyJurisdictionExemption.objects.get(exemption_code="RES")
        self.assertEqual(exemption.exemption_description, "")
        self.assertIn(
            "jur_exemption_dscr.txt missing; exemption descriptions will be blank",
            self._last_operation().warnings,
        )

    def test_the_operation_records_the_archive_it_loaded(self):
        write_archive(self.archive, "newer")

        self._import()

        self.assertEqual(
            self._last_operation().evidence["source_archive"],
            {
                "path": str(self.archive),
                "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
            },
        )

    def test_a_given_path_is_loaded_even_when_a_zip_exists(self):
        write_archive(self.archive, "newer")
        edited = write_folder(self.root / "edited", "older")

        self._import(path=str(edited))

        self.assertEqual(stored(), whole("older"))
        self.assertNotIn("source_archive", self._last_operation().evidence)
        self.assertTrue((edited / VALUE_MEMBER).is_file())

    def _run_another_import(self) -> Path:
        """Run an import that uses another source's folder, and return its copy of a file there."""
        buildings = self.extracted / "Real_building_land" / "building_res.txt"
        buildings.parent.mkdir(exist_ok=True)
        buildings.write_text("another import's file", encoding="utf-8")
        with audited_operation("harris", "fixture"):
            copy = working_source_root(self.extracted, extracted=True)
        return copy / buildings.relative_to(self.extracted)

    def _files(self) -> dict[Path, tuple[bytes, int]]:
        """Every file on disk: the zip, the extracted folders and what other imports kept."""
        return {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def _own_folder(self) -> Path:
        return self.extracted / ".imports" / str(self._last_operation().pk)

    def _assert_nothing_left(self, before: dict[Path, tuple[bytes, int]]) -> None:
        self.assertFalse(self._own_folder().exists())
        self.assertEqual(self._files(), before)

    def test_an_import_removes_its_own_folder_and_nothing_else(self):
        self._run_another_import()
        write_folder(self.folder, "older")
        write_archive(self.archive, "newer")
        for version in ("newer", "older"):
            if version == "older":
                self.archive.unlink()  # so the folder is loaded
            before = self._files()
            for dry_run in (True, False):
                with self.subTest(version=version, dry_run=dry_run):
                    self._import(dry_run=dry_run)

                    operation = self._last_operation()
                    self.assertEqual((operation.status, operation.warnings), ("completed", []))
                    self._assert_nothing_left(before)
            self.assertEqual(stored(), whole(version))

    def test_a_failed_import_removes_its_own_folder_and_nothing_else(self):
        self._run_another_import()
        cases: tuple[tuple[str, Callable[[], object], type[Exception]], ...] = (
            ("Extract directory not found", lambda: None, CommandError),
            (
                f"Missing required file(s) in {self.folder}: {VALUE_MEMBER}",
                lambda: (write_folder(self.folder, "older") / VALUE_MEMBER).unlink(),
                CommandError,
            ),
            (
                "Could not extract",
                lambda: corrupt(write_archive(self.archive, "newer")),
                CommandError,
            ),
            (
                f"Missing required file(s) in {self.archive}: {VALUE_MEMBER}",
                lambda: write_archive(self.archive, "newer", without=VALUE_MEMBER),
                CommandError,
            ),
            (
                "jur_value.txt: missing required column(s)",
                lambda: without_value_columns(self.archive),
                SourceLayoutError,
            ),
        )
        for message, stage, error in cases:
            with self.subTest(message):
                stage()
                before = self._files()

                with self.assertRaisesMessage(error, message):
                    self._import()

                operation = self._last_operation()
                self.assertEqual((operation.status, operation.warnings), ("failed", []))
                self._assert_nothing_left(before)

    def test_an_import_that_loses_the_county_writer_removes_its_own_folder(self):
        self._run_another_import()
        write_archive(self.archive, "newer")
        before = self._files()
        extracted: list[Path] = []

        def lose_the_writer(operation: ImportOperation, paths: list[Path], **identity) -> None:
            record_sources(operation, paths, **identity)
            extracted.extend(path for path in paths if path.is_file())
            CountyWriter.objects.filter(county="harris").update(operation=None)

        with (
            patch(f"{COMMAND}.record_sources", side_effect=lose_the_writer),
            self.assertRaises(FencedWriter),
        ):
            self._import()

        self.assertEqual(len(extracted), 4)
        self.assertEqual(self._last_operation().status, "failed")
        self._assert_nothing_left(before)

    @staticmethod
    def _kept(folder: Path) -> dict[str, bytes]:
        return {
            str(path.relative_to(folder)): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file()
        }

    def test_keep_extracted_keeps_only_the_files_of_the_zip_and_no_cleanup_removes_them(self):
        older = self._run_another_import()
        write_archive(self.archive, "newer")
        files = {
            f"Real_jur_exempt/{name}": text.encode() for name, text in members("newer").items()
        }
        folders = []
        for dry_run in (False, True):
            self._import(keep_extracted=True, dry_run=dry_run)
            self.assertEqual(self._last_operation().warnings, [])
            folders.append(self._own_folder())
        newer = self._run_another_import()

        ImportOperation.objects.update(finished_at=timezone.now() - timedelta(days=91))
        call_command("cleanup_import_sources", county="harris", reason="Old", stdout=io.StringIO())

        self.assertEqual((older.exists(), newer.exists()), (False, True))
        for folder, dry_run in zip(folders, (False, True), strict=True):
            with self.subTest(dry_run=dry_run):
                self.assertEqual(self._kept(folder), files)

    def test_keep_extracted_after_a_failure_keeps_the_files_if_there_are_any(self):
        without_value_columns(self.archive)
        with self.assertRaises(SourceLayoutError):
            self._import(keep_extracted=True)
        self.assertEqual(
            set(self._kept(self._own_folder())),
            {f"Real_jur_exempt/{name}" for name in members("newer")},
        )

        corrupt(write_archive(self.archive, "newer"))
        with self.assertRaisesMessage(CommandError, "Could not extract"):
            self._import(keep_extracted=True)
        self.assertFalse(self._own_folder().exists())

    def _assert_warned_of_its_own_folder(self) -> None:
        operation = self._last_operation()
        self.assertEqual(operation.status, "completed_with_warnings")
        (warning,) = operation.warnings
        self.assertIn(f"Could not remove {self._own_folder()}: ", warning)
        self.assertEqual(self.output.getvalue().count(warning), 1)

    def test_a_folder_that_cannot_be_removed_is_a_warning(self):
        self._run_another_import()
        write_archive(self.archive, "newer")

        with patch(f"{COMMAND}.shutil.rmtree", side_effect=OSError("disk busy")):
            self._import()

        self.assertEqual(stored(), whole("newer"))
        self._assert_warned_of_its_own_folder()

    def test_the_copy_of_a_read_only_folder_is_a_warning(self):
        write_folder(self.folder, "older").chmod(0o555)
        self.addCleanup(self.folder.chmod, 0o755)

        self._import()

        self.assertEqual(stored(), whole("older"))
        self._assert_warned_of_its_own_folder()

    def test_a_given_path_is_left_alone_and_gives_no_warning(self):
        self._run_another_import()
        write_folder(self.folder, "older")
        write_archive(self.archive, "newer")
        self._import(keep_extracted=True)
        kept = self._own_folder() / "Real_jur_exempt"
        for given in (write_folder(self.root / "edited", "older"), self.folder, kept):
            before = self._files()
            for options in ({}, {"dry_run": True}, {"keep_extracted": True}):
                with self.subTest(given=given, options=options):
                    self._import(path=str(given), **options)

                    operation = self._last_operation()
                    self.assertEqual((operation.status, operation.warnings), ("completed", []))
                    self._assert_nothing_left(before)

    def test_a_changed_file_in_the_copy_of_the_import_before_does_not_matter(self):
        self._run_another_import().write_text("changed", encoding="utf-8")
        write_archive(self.archive, "newer")

        self._import()

        operation = self._last_operation()
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(stored(), whole("newer"))


class LaterImportTests(DefaultImportYearTestCase):
    def test_a_building_import_starts_from_the_full_import_before_the_tax_rows(self):
        self.publish(2026)
        full = self.last_operation()
        self.enter_january()
        self.place("Real_jur_exempt.zip", zipped(members("newer")))
        self.call("import_hcad_jur_exempt", "--tax-year", str(TAX_YEAR), "--all-accounts")
        self.assertEqual(self.last_operation().status, "completed")
        BuildingDetail.objects.all().delete()

        self.call("import_building_data", "--skip-download")

        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(operation.warnings, [])
        self.assertEqual(
            operation.evidence["reused_from"],
            {str(self.root / name): str(full.pk) for name in ("downloads", "extracted")},
        )
