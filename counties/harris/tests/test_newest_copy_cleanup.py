"""After a source cleanup, a Harris import still starts from the newest files (#382).

An older zip lies in the download folder and an import has downloaded a newer one. Then 91 days
pass, ``cleanup_import_sources`` runs, and the next import is told not to download.

The cases in which source files of the newest copy changed follow the advice for that in
``docs/guides/DATABASE.md``, "Old import files".
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from datetime import timedelta
from html import unescape
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from counties.common.import_review import ImportReviewRejected
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tests.test_scheduled_source_cleanup import AdminDecisions
from counties.harris.etl_pipeline.completeness import CompletenessFailure, CompletenessReport
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tests.test_default_import_year import (
    ACCOUNT,
    AREAS,
    PARCELS,
    UNDATED_PARCELS,
    DefaultImportYearTestCase,
    buildings_zip,
    zipped,
)
from counties.harris.tests.test_load_gis_data import NEWER, OLDER, parcel_layer

FULL = ("etl_pipeline", "run", "--year", "2026")
BUILDINGS_ONLY = ("etl_pipeline", "run", "--scope", "building-only")


class NewestCopyCase(AdminDecisions, DefaultImportYearTestCase):
    county = "harris"

    def clean_up(self) -> None:
        """Run the cleanup when every import so far ended 91 days ago."""
        ImportOperation.objects.update(finished_at=timezone.now() - timedelta(days=91))
        self.call("cleanup_import_sources", "--county", "harris", "--reason", "Expired")
        self.assertEqual(self.last_operation().status, "completed")

    def download_copy(self, operation: ImportOperation) -> Path:
        return self.root / "downloads" / ".imports" / str(operation.pk)

    def assert_stopped_by_the_copy_of(self, operation: ImportOperation, *command: str) -> None:
        with self.assertRaisesMessage(
            RuntimeError, f"Retained source files changed or are unavailable: {operation.pk}"
        ):
            self.call(*command)


class NewestCopyTests(NewestCopyCase):
    def load_newer_parcels(self, layer: str = "Parcels.shp") -> bytes:
        """Load the zip that HCAD serves, which is newer than the one in the download folder."""
        self.place("Parcels.zip", zipped(parcel_layer(OLDER, layer)))
        # Only the undated file is served, so the year in which the test runs does not matter.
        self.site.pop(self.url(2026, PARCELS), None)
        self.site[UNDATED_PARCELS] = newer = zipped(parcel_layer(NEWER, layer))
        self.call("load_gis_data")
        self.assert_stored(NEWER)
        return newer

    def load_kept_parcels(self) -> ImportOperation:
        PropertyRecord.objects.update(longitude=None)
        self.call("load_gis_data", "--skip-download")
        return self.last_operation()

    def assert_stored(self, longitude: float) -> None:
        self.assertAlmostEqual(float(PropertyRecord.objects.get().longitude), longitude, places=4)

    def assert_the_newer_parcels_are_loaded_again(self, layer: str) -> None:
        PropertyRecord.objects.create(account_number=ACCOUNT, is_residential=True)
        self.load_newer_parcels(layer)
        self.clean_up()

        operation = self.load_kept_parcels()

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_load_gis_data_stores_the_coordinates_of_the_newer_shapefile(self):
        self.assert_the_newer_parcels_are_loaded_again("Parcels.shp")

    def test_load_gis_data_stores_the_coordinates_of_the_newer_geodatabase(self):
        self.assert_the_newer_parcels_are_loaded_again("Parcels.gdb")

    def test_restoring_the_files_of_a_changed_copy_is_enough(self):
        PropertyRecord.objects.create(account_number=ACCOUNT, is_residential=True)
        newer = self.load_newer_parcels()
        loaded = self.last_operation()
        archive = self.download_copy(loaded) / "Parcels.zip"
        (layer,) = (self.root / "extracted" / ".imports" / str(loaded.pk)).rglob("Parcels.shp")
        archive.unlink()
        layer.write_bytes(b"changed")
        self.clean_up()
        self.assert_stopped_by_the_copy_of(loaded, "load_gis_data")
        archive.write_bytes(newer)
        self.assert_stopped_by_the_copy_of(loaded, "load_gis_data", "--skip-download")
        with zipfile.ZipFile(archive) as contents:
            layer.write_bytes(contents.read(layer.name))

        operation = self.load_kept_parcels()

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def assert_the_newer_buildings_are_published_again(self, *command: str) -> None:
        # Placed before 2026 is published: a zip placed later is the operator's choice.
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.publish(2026)
        self.call("load_gis_data")
        self.clean_up()
        BuildingDetail.objects.update(heat_area=1)

        self.call(*command, "--skip-download")

        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(operation.warnings, [])

    def test_import_building_data_publishes_the_newer_buildings(self):
        self.assert_the_newer_buildings_are_published_again("import_building_data")

    def test_a_building_only_pipeline_run_publishes_the_newer_buildings(self):
        self.assert_the_newer_buildings_are_published_again(*BUILDINGS_ONLY)

    def assert_the_buildings_are_published_again(self) -> None:
        BuildingDetail.objects.update(heat_area=1)

        self.call(*BUILDINGS_ONLY)

        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(operation.warnings, [])

    def test_removing_a_file_added_to_the_published_copy_is_enough(self):
        self.publish(2026)
        published = self.last_operation()
        added = self.download_copy(published) / "added.zip"
        added.write_bytes(b"added")
        self.assert_stopped_by_the_copy_of(published, *BUILDINGS_ONLY)
        added.unlink()

        self.assert_the_buildings_are_published_again()

    def test_the_copy_of_a_dry_run_replaces_the_one_before_it(self):
        self.publish(2026)
        self.call("load_gis_data")
        loaded = self.last_operation()
        self.call(*BUILDINGS_ONLY, "--dry-run")
        dry_run = self.last_operation()

        self.clean_up()

        self.assertFalse(self.download_copy(loaded).exists())
        self.assertTrue(self.download_copy(dry_run).is_dir())

    def load_after_a_rejection(self, scope: str) -> tuple[ImportCandidate, ImportOperation, bytes]:
        """Load the newer parcels, clean up while a candidate waits, reject it and load again."""
        self.publish(2026)
        newer = self.load_newer_parcels()
        loaded = self.last_operation()
        self.call("etl_pipeline", "run", "--scope", scope, "--year", "2026", "--prepare-only")
        candidate = ImportCandidate.objects.get(operation=self.last_operation())
        self.assertEqual(candidate.state, "prepared")
        self.clean_up()
        self.client.force_login(self.operator)
        self.assertEqual(self.review(candidate, "rejected"), "rejected")

        operation = self.load_kept_parcels()

        self.assert_stored(NEWER)
        self.assertEqual(
            operation.evidence["reused_from"][str(self.root / "downloads")], str(loaded.pk)
        )
        return candidate, operation, newer

    def test_load_gis_data_after_a_waiting_candidate_was_rejected(self):
        _, operation, _ = self.load_after_a_rejection("building-only")

        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_load_gis_data_after_a_waiting_candidate_with_the_same_parcels_was_rejected(self):
        candidate, operation, newer = self.load_after_a_rejection("full")

        self.assertEqual(
            operation.warnings,
            [
                f"Using {self.download_copy(operation) / 'Parcels.zip'} "
                f"(SHA-256 {hashlib.sha256(newer).hexdigest()}). Rejected candidate "
                f"{candidate.pk} held this file, and no published candidate has since"
            ],
        )


class LostFileTests(NewestCopyCase):
    """A file of the newest copy was changed or lost, and nobody has that version any more."""

    def assert_fails_with(self, message: str, *command: str) -> None:
        """The command raises ``message``, and Imports in Django admin shows it."""
        with self.assertRaises((RuntimeError, ImportReviewRejected)) as raised:
            self.call(*command)
        self.assertEqual(str(raised.exception), message)
        operation = self.last_operation()
        self.assertEqual((operation.status, operation.errors), ("failed", [message]))
        self.client.force_login(self.operator)
        page = self.client.get(reverse("admin:data_importoperation_changelist"))
        self.assertIn(json.dumps([message]), unescape(page.content.decode()))

    def test_the_error_names_the_folder_and_what_is_wrong_with_each_file(self):
        self.publish(2026)
        published = self.last_operation()
        folder = self.download_copy(published)
        (folder / "Real_building_land.zip").unlink()
        (folder / "Parcels.zip").write_bytes(b"changed")
        (folder / "added.zip").write_bytes(b"added")

        self.assert_fails_with(
            f"Retained source files changed or are unavailable: {published.pk}. In {folder}, "
            "missing: Real_building_land.zip; changed: Parcels.zip; added: added.zip. "
            'See "Old import files" in docs/guides/DATABASE.md',
            *BUILDINGS_ONLY,
        )

    def assert_added_files_are_named(self, folder: Path, names: str) -> None:
        self.assert_fails_with(
            f"Retained source files changed or are unavailable: {folder.name}. In {folder}, "
            f'added: {names}. See "Old import files" in docs/guides/DATABASE.md',
            *BUILDINGS_ONLY,
        )

    def test_the_error_names_five_files_of_a_kind_and_counts_the_others(self):
        self.publish(2026)
        folder = self.download_copy(self.last_operation())
        first_five = "added1.zip, added2.zip, added3.zip, added4.zip, added5.zip"

        for number in range(1, 6):
            (folder / f"added{number}.zip").write_bytes(b"added")
        self.assert_added_files_are_named(folder, first_five)

        for number in (6, 7):
            (folder / f"added{number}.zip").write_bytes(b"added")
        self.assert_added_files_are_named(folder, f"{first_five} and 2 more")

    def test_an_added_file_whose_name_is_not_utf_8_is_named_escaped(self):
        self.publish(2026)
        folder = self.download_copy(self.last_operation())
        (folder / os.fsdecode(b"caf\xe9.zip")).write_bytes(b"added")

        self.assert_added_files_are_named(folder, r"caf\udce9.zip")

    def test_an_import_that_needs_a_file_of_a_deleted_folder_names_it(self):
        self.publish(2026)
        folder = self.download_copy(self.last_operation())
        shutil.rmtree(folder)

        self.assert_fails_with(
            f"Retained source unavailable: {folder / 'Real_acct_owner.zip'}; "
            "prepare fresh evidence",
            *BUILDINGS_ONLY,
        )

    def lose_the_buildings_of_the_newest_copy(self) -> ImportOperation:
        """Delete the newest building zip that was kept, so that every import stops."""
        newest = self.last_operation()
        (self.download_copy(newest) / "Real_building_land.zip").unlink()
        for command in (BUILDINGS_ONLY, (*BUILDINGS_ONLY, "--skip-download"), FULL):
            self.assert_stopped_by_the_copy_of(newest, *command)
        self.assert_stopped_by_the_copy_of(newest, "load_gis_data")
        return newest

    def publish_newer_buildings_than_the_download_folder_has(self) -> None:
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.publish(2026)

    def assert_the_newer_buildings_load_without_a_download(self) -> None:
        BuildingDetail.objects.update(heat_area=1)

        self.call(*BUILDINGS_ONLY, "--skip-download")

        operation = self.last_operation()
        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assertEqual(operation.warnings, [])
        self.call("load_gis_data", "--skip-download")
        self.assertEqual(self.last_operation().status, "completed")

    def assert_a_full_import_replaces_the_deleted_folder(self) -> None:
        newest = self.lose_the_buildings_of_the_newest_copy()

        shutil.rmtree(self.download_copy(newest))
        self.call(*FULL)

        full = self.last_operation()
        self.assert_published(full, year=2026, area=AREAS[2026])
        self.assertIn(
            f"Retained sources of {newest.pk} are unavailable; copied the base root", full.warnings
        )
        self.assert_the_newer_buildings_load_without_a_download()

    def test_the_way_out_for_the_copy_of_the_published_dataset(self):
        self.publish_newer_buildings_than_the_download_folder_has()

        self.assert_a_full_import_replaces_the_deleted_folder()

    def test_the_way_out_for_the_copy_of_an_import_without_a_candidate(self):
        self.publish_newer_buildings_than_the_download_folder_has()
        self.call("load_gis_data")

        self.assert_a_full_import_replaces_the_deleted_folder()

    def assert_rejecting_the_candidate_is_enough(self, state: str) -> None:
        newest = self.lose_the_buildings_of_the_newest_copy()
        candidate = ImportCandidate.objects.get(operation=newest)
        self.assertEqual(candidate.state, state)
        self.client.force_login(self.operator)

        self.assertEqual(self.review(candidate, "rejected"), "rejected")

        self.assert_the_newer_buildings_load_without_a_download()

    def test_the_way_out_for_the_copy_of_a_prepared_candidate(self):
        self.publish_newer_buildings_than_the_download_folder_has()
        self.call(*FULL, "--prepare-only")

        self.assert_rejecting_the_candidate_is_enough("prepared")

    def test_the_way_out_for_the_copy_of_a_blocked_candidate(self):
        self.publish_newer_buildings_than_the_download_folder_has()
        failure = CompletenessFailure("Quality Code", "Quality Code: only 0.0% populated")
        with patch(
            "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
            return_value=CompletenessReport(lines=(), failures=(failure,)),
        ):
            self.call(*FULL, "--allow-partial")

        self.assert_rejecting_the_candidate_is_enough("blocked")
