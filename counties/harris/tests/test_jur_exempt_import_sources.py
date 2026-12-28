"""Which files ``import_hcad_jur_exempt`` loads and leaves across a sequence of imports."""

from __future__ import annotations

import hashlib
import io
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_source_selection import working_source_root
from counties.common.import_writers import FencedWriter
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption
from counties.harris.models import BuildingDetail
from counties.harris.tests.damaged_archives import (
    add_nameless_file,
    break_checksum,
    corrupt_member_part_way,
    encrypt_member,
)
from counties.harris.tests.hcad_imports import AREAS, DefaultImportYearTestCase, zipped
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

COMMAND = "counties.harris.management.commands.import_hcad_jur_exempt"


def corrupt(archive: Path) -> None:
    corrupt_member_part_way(archive, VALUE_MEMBER)


def wrong_checksum(archive: Path) -> None:
    break_checksum(archive, VALUE_MEMBER)


def encrypted(archive: Path) -> None:
    encrypt_member(archive, VALUE_MEMBER)


def not_a_zip(archive: Path) -> None:
    archive.write_text("<html>Service unavailable</html>", encoding="utf-8")


#: A ``jur_value.txt`` that lacks every column but ``acct``, and how the command describes it.
VALUES_WITHOUT_COLUMNS = "acct\n0\n"
MISSING_COLUMNS = (
    "jur_value.txt: missing required column(s) tax_district, pct_district, appraised_val, "
    "taxable_val; header is acct"
)


def without_value_columns(archive: Path) -> None:
    write_archive(archive, "newer", without=VALUE_MEMBER)
    with zipfile.ZipFile(archive, "a") as contents:
        contents.writestr(VALUE_MEMBER, VALUES_WITHOUT_COLUMNS)


def folder_without_value_columns(folder: Path) -> Path:
    write_folder(folder, "newer")
    (folder / VALUE_MEMBER).write_text(VALUES_WITHOUT_COLUMNS, encoding="utf-8")
    return folder


UNREADABLE: tuple[Callable[[Path], None], ...] = (
    corrupt,
    wrong_checksum,
    encrypted,
    not_a_zip,
    add_nameless_file,
)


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

    def test_the_damaged_archives_fail_after_a_part_of_the_file_was_written(self):
        """What the tests above need: rows on disk that look like a file, but not all of them."""
        for damage in (corrupt, wrong_checksum):
            with self.subTest(damage=damage.__name__):
                damage(write_archive(self.archive, "newer"))
                folder = self.root / damage.__name__
                with (
                    zipfile.ZipFile(self.archive) as contents,
                    self.assertRaises((zipfile.BadZipFile, zlib.error)),
                ):
                    contents.extractall(folder)
                written = (folder / VALUE_MEMBER).stat().st_size
                self.assertGreater(written, 0)
                self.assertLess(written, len(members("newer")[VALUE_MEMBER]))

    def _no_source(self) -> str:
        return (
            f"Neither {self.archive} nor the folder {self.folder} exists. Download the zip first "
            '(python manage.py etl_pipeline download --source "Real Jur Exempt" --year 2025, and '
            "check that the URL it prints is of 2025)."
        )

    def test_a_deleted_zip_is_not_replaced_by_the_files_checked_before(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        write_archive(self.archive, "older")
        self._import(dry_run=True)

        self.archive.unlink()
        self._assert_refused(self._no_source())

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
        cases: tuple[tuple[str, Callable[[], object]], ...] = (
            (self._no_source(), lambda: None),
            (
                f"Missing required file(s) in {self.folder}: {VALUE_MEMBER}",
                lambda: (write_folder(self.folder, "older") / VALUE_MEMBER).unlink(),
            ),
            (
                "Could not extract",
                lambda: corrupt(write_archive(self.archive, "newer")),
            ),
            (
                f"Missing required file(s) in {self.archive}: {VALUE_MEMBER}",
                lambda: write_archive(self.archive, "newer", without=VALUE_MEMBER),
            ),
            (
                f"Could not read the files in {self.archive}: {MISSING_COLUMNS}",
                lambda: without_value_columns(self.archive),
            ),
        )
        for message, stage in cases:
            with self.subTest(message):
                stage()
                before = self._files()

                with self.assertRaisesMessage(CommandError, message):
                    self._import()

                operation = self._last_operation()
                self.assertEqual((operation.status, operation.warnings), ("failed", []))
                self._assert_nothing_left(before)

    def _assert_refused(self, message: str, **options) -> None:
        """Import, and expect exactly this error, the stored rows kept and nothing left behind."""
        rows, before = stored(), self._files()

        with self.assertRaises(CommandError) as raised:
            self._import(**options)

        self.assertEqual(str(raised.exception), message)
        self.assertNotIn(".imports", message)
        operation = self._last_operation()
        self.assertEqual((operation.status, operation.errors), ("failed", [message]))
        self.assertEqual(stored(), rows)
        self._assert_nothing_left(before)

    def test_a_missing_column_names_the_files_that_the_user_gave(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        given = folder_without_value_columns(self.root / "given")
        folder_without_value_columns(self.folder)

        for source, options in ((given, {"path": str(given)}), (self.folder, {})):
            with self.subTest(source=source):
                self._assert_refused(
                    f"Could not read the files in {source}: {MISSING_COLUMNS}", **options
                )

        without_value_columns(self.archive)
        self._assert_refused(f"Could not read the files in {self.archive}: {MISSING_COLUMNS}")

    def test_a_file_saved_as_utf_16_fails_with_an_error_that_names_it(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        given = write_folder(self.root / "given", "newer")
        write_folder(self.folder, "newer")
        utf_16 = b"\xff\xfe" + "acct\ttax_district\n0\t000\n".encode("utf-16-le")
        for folder in (given, self.folder):
            (folder / VALUE_MEMBER).write_bytes(utf_16)

        for source, options in (
            (given, {"path": str(given)}),
            (self.folder, {}),
            (self.archive, {}),
        ):
            if source == self.archive:
                write_archive(self.archive, "newer", without=VALUE_MEMBER)
                with zipfile.ZipFile(self.archive, "a") as contents:
                    contents.writestr(VALUE_MEMBER, utf_16)
            with self.subTest(source=source):
                rows, before = stored(), self._files()

                with self.assertRaisesMessage(
                    CommandError, f"Could not read the files in {source}: {VALUE_MEMBER}: "
                ):
                    self._import(**options)

                operation = self._last_operation()
                self.assertEqual(operation.status, "failed")
                self.assertIsNotNone(operation.finished_at)
                (error,) = operation.errors
                self.assertIn(
                    f"Could not read the files in {source}: {VALUE_MEMBER}: missing required "
                    "column(s) acct, tax_district, pct_district, appraised_val, taxable_val; "
                    r"header is ÿþa\x00c\x00c\x00t\x00",
                    error,
                )
                self.assertEqual(stored(), rows)
                self._assert_nothing_left(before)

    def test_a_given_path_that_does_not_exist_is_named(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        missing = self.root / "missing"

        self._assert_refused(f"Extract directory not found: {missing}", path=str(missing))

    def test_a_zip_that_holds_a_file_without_a_usable_name_is_refused(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        for name in ("..", ".", "", "../.", "/.."):
            with self.subTest(name=name):
                add_nameless_file(write_archive(self.archive, "newer"), name)

                self._assert_refused(
                    f"Could not extract {self.archive}: it holds a file without a usable name "
                    f"({name!r}). Replace it with a readable copy, then import again."
                )

    def test_a_zip_that_holds_a_file_and_a_folder_of_the_same_name_is_refused(self):
        self._import(path=str(write_folder(self.root / "loaded", "loaded")))
        for added, name in (
            ((f"{VALUE_MEMBER}/x",), VALUE_MEMBER),
            ((f"{VALUE_MEMBER}/",), VALUE_MEMBER),
            ((f"./{VALUE_MEMBER}//../x/y",), VALUE_MEMBER),
            (("notes/", "/notes"), "notes"),
            (("a/b/c", "a/b"), "a/b"),
        ):
            with self.subTest(added=added):
                write_archive(self.archive, "newer")
                with zipfile.ZipFile(self.archive, "a") as contents:
                    for member in added:
                        contents.writestr(member, "")

                self._assert_refused(
                    f"Could not extract {self.archive}: it holds a file and a folder of the same "
                    f"name ({name!r}). Replace it with a readable copy, then import again."
                )

    def test_a_zip_with_files_in_folders_is_extracted_whole(self):
        write_archive(self.archive, "newer")
        extra = {"notes/": "", "notes/a.txt": "a", "notes/more/a.txt": "b", "notes.txt": "c"}
        with zipfile.ZipFile(self.archive, "a") as contents:
            for name, text in extra.items():
                contents.writestr(name, text)

        self._import(keep_extracted=True)

        self.assertEqual(stored(), whole("newer"))
        kept = self._kept(self._own_folder() / "Real_jur_exempt")
        self.assertEqual(
            {name: text for name, text in kept.items() if name.startswith("notes")},
            {"notes/a.txt": b"a", "notes/more/a.txt": b"b", "notes.txt": b"c"},
        )

    def test_a_zip_is_loaded_if_only_a_part_of_a_name_or_only_a_folder_is_nameless(self):
        write_archive(self.archive, "newer")
        with zipfile.ZipFile(self.archive, "a") as contents:
            for name in ("./", "./notes.txt", "x/.."):
                contents.writestr(name, "")

        self._import()

        self.assertEqual(stored(), whole("newer"))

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
        with self.assertRaisesMessage(CommandError, MISSING_COLUMNS):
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
