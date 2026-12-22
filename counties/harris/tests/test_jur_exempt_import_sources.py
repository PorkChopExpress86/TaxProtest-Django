"""Which files ``import_hcad_jur_exempt`` loads across a sequence of imports."""

from __future__ import annotations

import hashlib
import io
import tempfile
from collections.abc import Callable
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption
from counties.harris.tests.damaged_archives import (
    break_checksum,
    corrupt_member_part_way,
    encrypt_member,
)
from counties.harris.tests.jur_exempt_sources import (
    DESCRIPTION_MEMBER,
    TAX_YEAR,
    VALUE_MEMBER,
    stored,
    whole,
    write_archive,
    write_folder,
)


def corrupt(archive: Path) -> None:
    corrupt_member_part_way(archive, VALUE_MEMBER)


def wrong_checksum(archive: Path) -> None:
    break_checksum(archive, VALUE_MEMBER)


def encrypted(archive: Path) -> None:
    encrypt_member(archive, VALUE_MEMBER)


def not_a_zip(archive: Path) -> None:
    archive.write_text("<html>Service unavailable</html>", encoding="utf-8")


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
        call_command(
            "import_hcad_jur_exempt",
            tax_year=TAX_YEAR,
            all_accounts=True,
            stdout=io.StringIO(),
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
