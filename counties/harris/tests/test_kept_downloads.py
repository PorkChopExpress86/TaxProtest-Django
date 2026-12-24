"""A Harris import keeps a newer download over the older zip in the base root (#318)."""

from __future__ import annotations

import zipfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings

from counties.common.import_source_digests import is_source_file
from counties.common.models import ImportOperation
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisImportRequest,
    HarrisImportResult,
    HarrisPreview,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.test_assessment_history_sources import (
    HEARING,
    HEARING_MEMBER,
    REAL_ACCOUNT,
    REAL_MEMBER,
)
from counties.harris.tests.test_assessment_history_years import (
    HcadSiteTestCase,
    certified,
    heard,
    hearings,
    real_accounts,
)


class KeptHistoryDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        # The zip the operator placed holds no hearing for the year; HCAD's has them.
        self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2026))
        self.write_archive(2026, HEARING, HEARING_MEMBER, hearings(2025))
        self.post_real_accounts(2026)
        self.post_hearings(2026)

    def test_an_unrelated_zip_in_the_base_root_does_not_bring_back_the_older_one(self):
        self.download_and_import()
        self.assertEqual(self.values(), heard(2026))
        self.write_archive(2024, REAL_ACCOUNT, REAL_MEMBER, real_accounts(2024))

        operation = self.run_import()

        self.assertEqual(self.values(), heard(2026))
        self.assertEqual(operation.warnings, [])

    def test_the_download_of_a_failed_import_is_named_but_not_used(self):
        self.post(2026, REAL_ACCOUNT, real_accounts(2025))  # refused: another year's rows
        with self.assertRaises(RuntimeError):
            self.download_and_import()
        failed = self.operation

        operation = self.run_import()

        self.assertEqual(self.values(), certified(2026))
        self.assertEqual(operation.status, "completed_with_warnings")
        for name in ("Real_acct_owner.zip", "Hearing_files.zip"):
            not_used = self.download_root / ".imports" / str(failed.pk) / "2026" / name
            (warning,) = [text for text in operation.warnings if str(not_used) in text]
            self.assertIn(f"{operation.pk}/2026/{name}", warning)

    def test_a_fetched_archive_is_not_compared_with_a_failed_import_s(self):
        self.post(2026, REAL_ACCOUNT, real_accounts(2025))
        with self.assertRaises(RuntimeError):
            self.download_and_import()
        self.post_real_accounts(2026)

        operation = self.download_and_import()

        self.assertEqual((operation.status, operation.warnings), ("completed", []))


class KeptPropertyDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(
                HCAD_DOWNLOAD_DIR=str(self.download_root), HCAD_EXTRACT_DIR=str(self.extract_root)
            )
        )
        self.archive = self.download_root / "Real_acct_owner.zip"
        self.place(real_accounts(2026))

    def place(self, text: str) -> None:
        """Put a real-account zip straight into the base download folder."""
        placed = self.write_archive(2026, REAL_ACCOUNT, REAL_MEMBER, text)
        placed.replace(self.archive)

    def preview(self, *, fetch: bool = False) -> tuple[HarrisImportResult, ImportOperation]:
        request = HarrisImportRequest(
            plan=HarrisImportPlan.from_legacy_scope("property-only"),
            data_year=2026,
            acquisition=(
                HarrisAcquisitionMode.FETCH if fetch else HarrisAcquisitionMode.REUSE_DOWNLOADED
            ),
            load=HarrisPreview(),
        )
        with self.serving():
            result = run_harris_import(request)
        return result, ImportOperation.objects.get(pk=result.operation_id)

    def fetch_only_2025(self) -> ImportOperation:
        """Fetch 2026 while HCAD has only 2025's file, which the import refuses."""
        self.post_real_accounts(2025)
        result, operation = self.preview(fetch=True)
        self.assertFalse(result.success)
        return operation

    def test_a_replaced_zip_does_not_take_the_acquired_year_of_the_one_it_replaced(self):
        (self.download_root / "Hearing_files.zip").write_bytes(b"unrelated")
        fetched = self.fetch_only_2025()
        # As if it had been accepted, so that the next import starts from its files.
        ImportOperation.objects.filter(pk=fetched.pk).update(status="completed")

        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                if replaced:
                    self.place(real_accounts(2026) + "ACCT3\t2026\t1\n")
                    ImportOperation.objects.exclude(pk=fetched.pk).delete()
                result, operation = self.preview()

                self.assertEqual(
                    operation.evidence["reused_from"][str(self.download_root)], str(fetched.pk)
                )
                self.assertEqual("acquired source year 2025" in str(result.errors), not replaced)
                self.assertEqual("acquired_sources" in operation.evidence, not replaced)

    def test_a_reused_zip_older_than_a_failed_import_s_download_is_a_warning(self):
        refused = self.fetch_only_2025()

        _, operation = self.preview()

        (warning,) = operation.warnings
        self.assertIn(str(self.download_root / ".imports" / str(refused.pk)), warning)

    def test_a_scheduled_fetch_after_a_failed_one_has_no_warning(self):
        self.fetch_only_2025()
        self.post_real_accounts(2026)

        _, operation = self.preview(fetch=True)

        self.assertFalse([text for text in operation.warnings if "downloaded later" in text])


class KeptParcelDownloadTests(HcadSiteTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(
                HCAD_DOWNLOAD_DIR=str(self.download_root), HCAD_EXTRACT_DIR=str(self.extract_root)
            )
        )
        self.source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)
        self.layer = Path(DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(self.source.source_id))
        self.older = self.extract_root / self.layer / "Parcels.shp"
        self.older.parent.mkdir()
        self.older.write_text("older layer")
        served = self.write_archive(2026, self.source.source_id, "Parcels.shp", "newer layer")
        self.site[self.source.fallback_url] = served.read_bytes()
        served.unlink()

    def load(self, *flags: str, fails: bool = False) -> str:
        """Run the command and return the text of the layer it loaded."""
        loaded: list[str] = []

        def read_layer(path: str, **_options) -> int:
            loaded.append(Path(path).read_text())
            if fails:
                raise CommandError("bad layer")
            return 1

        loader = "counties.harris.management.commands.load_gis_data.load_gis_parcels"
        with self.serving(), patch(loader, side_effect=read_layer):
            call_command("load_gis_data", *flags, stdout=StringIO())
        return loaded[0]

    def parcels_zip(self) -> Path:
        """Make a zip that holds the newer layer and its attributes, outside the base roots."""
        made = self.write_archive(2026, self.source.source_id, "Parcels.shp", "newer layer")
        with zipfile.ZipFile(made, "a") as archive:
            archive.writestr("Parcels.dbf", "newer attributes")
        return made.rename(self.download_root.with_name("made.zip"))

    def working_layer(self) -> dict[str, str]:
        """Return the source files in the last import's own copy of the layer's folder."""
        working = self.extract_root / ".imports" / str(ImportOperation.objects.first().pk)
        files = (working / self.layer).iterdir()
        return {path.name: path.read_text() for path in files if is_source_file(path)}

    def test_skip_download_keeps_the_newer_layer_when_the_base_root_gets_another_folder(self):
        self.assertEqual(self.load(), "newer layer")
        other = self.extract_root / "Hearing_files" / HEARING_MEMBER
        other.parent.mkdir()
        other.write_text(hearings(2026))

        self.assertEqual(self.load("--skip-download"), "newer layer")

    def test_the_downloaded_zip_replaces_every_file_of_a_layer_changed_in_the_base_root(self):
        self.site[self.source.fallback_url] = self.parcels_zip().read_bytes()
        self.older.with_suffix(".dbf").write_text("older attributes")
        self.older.with_suffix(".prj").write_text("older projection")
        self.assertEqual(self.load(), "newer layer")
        self.older.write_text("chosen layer")

        self.assertEqual(self.load("--skip-download"), "newer layer")

        self.assertEqual(
            self.working_layer(), {"Parcels.shp": "newer layer", "Parcels.dbf": "newer attributes"}
        )

    def test_a_layer_changed_in_the_base_root_never_takes_the_attributes_of_a_removed_zip(self):
        zip_on_disk = self.parcels_zip().rename(self.download_root / self.source.filename)
        self.older.with_suffix(".dbf").write_text("older attributes")
        self.assertEqual(self.load("--skip-download"), "newer layer")
        zip_on_disk.unlink()
        self.older.write_text("chosen layer")

        self.assertEqual(self.load("--skip-download"), "chosen layer")

        self.assertEqual(
            self.working_layer(), {"Parcels.shp": "chosen layer", "Parcels.dbf": "older attributes"}
        )

    def test_skip_download_warns_of_the_layer_a_failed_run_downloaded(self):
        older_zip = self.write_archive(2026, HcadSourceId.GIS_PARCELS, "Parcels.shp", "older layer")
        older_zip.replace(self.download_root / older_zip.name)
        with self.assertRaises(CommandError):
            self.load(fails=True)
        failed = ImportOperation.objects.first()

        self.assertEqual(self.load("--skip-download"), "older layer")

        (warning,) = [
            text for text in ImportOperation.objects.first().warnings if "Parcels.zip" in text
        ]
        self.assertIn(str(self.download_root / ".imports" / str(failed.pk)), warning)
