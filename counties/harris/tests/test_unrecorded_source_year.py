"""A Harris import says when no import recorded the year of a file it uses (#346).

Cases run the real commands against a fake HCAD site with the clock at January 2027. Unless a
class says otherwise, 2026 was published first through a real full import, and HCAD serves the
2026 files. Living areas differ between years, so the published one names the building file used.
"""

from __future__ import annotations

from django.core.management import CommandError

from counties.harris.etl_pipeline.tests.test_harris_import import extracted
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.tests.hcad_imports import (
    AREAS,
    BUILDING_RUN,
    BUILDINGS,
    GIS_RUN,
    KEPT,
    PARCELS,
    UNDATED_PARCELS,
    UNRECORDED_2026,
    VALUES,
    UnrecordedYearTestCase,
    buildings_warning,
    other_parcels_zip,
    owners_zip,
    parcels_warning,
)


class PlacedFileTests(UnrecordedYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def test_a_downloaded_file_of_the_next_year_is_loaded_with_a_warning(self):
        self.post_year(2027)
        self.site[self.url(2027, PARCELS)] = other_parcels_zip()
        self.call("etl_pipeline", "download")

        operation = self.run_command(*BUILDING_RUN, KEPT)

        self.assert_published(operation, year=2026, area=AREAS[2027])
        self.assert_year_warnings(operation, buildings_warning(2026))
        self.assert_printed(buildings_warning(2026))

        operation = self.run_command(*GIS_RUN, KEPT)

        self.assert_published(operation, year=2026, area=AREAS[2027])
        self.assert_year_warnings(operation, parcels_warning(2026))
        self.assert_printed(parcels_warning(2026))
        self.assertFalse(self.parcels_unconfirmed(operation))

    def test_a_full_import_of_placed_zips_warns_of_each_file_its_rows_do_not_date(self):
        self.place("Real_acct_owner.zip", owners_zip(2027))
        self.place_buildings(2025)
        self.place("Parcels.zip", other_parcels_zip())

        operation = self.run_command("import_all_data", KEPT)

        self.assertEqual((operation.status, operation.requested_year), ("published", 2027))
        self.assertEqual(PropertyRecord.objects.get().value, VALUES[2027])
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2025])
        expected = (buildings_warning(2027), parcels_warning(2027))
        self.assert_year_warnings(operation, *expected)
        self.assert_printed(*expected)

    def test_the_building_command_prints_the_warning(self):
        self.place_buildings(2025)
        self.call("etl_pipeline", "extract")

        operation = self.run_command("import_building_data", KEPT)

        self.assert_published(operation, year=2026, area=AREAS[2025])
        self.assert_year_warnings(operation, buildings_warning(2026))
        self.assertEqual(
            self.lines[-5:],
            [
                "",
                "Warnings:",
                f"  - {buildings_warning(2026)}",
                "Homes ready in this import: 1 for search, 1 for comparables, "
                "reports not supported.",
                "Authoritative building import completed (completed).",
            ],
        )

    def test_a_second_import_of_the_placed_zip_warns_again(self):
        self.place_buildings(2025)

        for _ in range(2):
            operation = self.run_command(*BUILDING_RUN, KEPT)

            self.assert_published(operation, year=2026, area=AREAS[2025])
            self.assert_year_warnings(operation, buildings_warning(2026))

    def test_following_the_building_advice_loads_the_years_file_and_ends_the_warning(self):
        self.place_buildings(2025)
        self.assert_year_warnings(self.run_command(*BUILDING_RUN, KEPT), buildings_warning(2026))

        for command in (BUILDING_RUN, (*BUILDING_RUN, KEPT)):
            with self.subTest(command):
                operation = self.run_command(*command)

                self.assert_published(operation, year=2026, area=AREAS[2026])
                self.assert_year_warnings(operation)

    def test_following_the_parcels_advice_before_the_dated_file_is_posted(self):
        del self.site[self.url(2026, PARCELS)]
        self.place("Parcels.zip", other_parcels_zip())
        operation = self.run_command(*GIS_RUN, KEPT)
        self.assert_year_warnings(operation, parcels_warning(2026))

        operation = self.run_command(*GIS_RUN)

        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assert_year_warnings(operation)
        self.assertTrue(self.parcels_unconfirmed(operation))

    def test_a_dry_run_stores_the_warning_and_completes(self):
        self.place_buildings(2025)

        operation = self.run_command(*BUILDING_RUN, KEPT, "--dry-run")

        self.assertEqual(operation.status, "completed")
        self.assert_year_warnings(operation, buildings_warning(2026))
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2026])

    def test_a_best_effort_import_whose_download_failed_warns_of_the_file_on_disk(self):
        self.place_buildings(2025)
        self.site[self.url(2026, BUILDINGS)] = 503

        operation = self.run_command(*BUILDING_RUN, "--allow-partial")

        self.assertIn("Failed downloads: Real Building Land", operation.errors)
        self.assert_year_warnings(operation, buildings_warning(2026))

    def test_parcels_that_load_gis_data_downloaded_have_no_year_that_an_import_reads(self):
        # The command asks for the parcels of the real clock's year first.
        self.site[self.url(2026, PARCELS)] = self.site[UNDATED_PARCELS] = other_parcels_zip()
        self.call("load_gis_data")

        operation = self.run_command(*GIS_RUN, KEPT)

        self.assert_published(operation, year=2026, area=AREAS[2026])
        self.assert_year_warnings(operation, parcels_warning(2026))

    def test_recovering_a_publication_that_used_a_placed_zip_gives_no_warning(self):
        self.place_buildings(2025)
        operation = self.run_command(*BUILDING_RUN, KEPT)
        self.assert_year_warnings(operation, buildings_warning(2026))

        recovery = self.recover(operation)

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.assert_year_warnings(recovery)


class RecordedYearTests(UnrecordedYearTestCase):
    """The year of a file that an earlier import downloaded is known, however long ago that was."""

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def assert_refused(self, name: str, *command: str) -> None:
        candidates = published_year(), BuildingDetail.objects.get().pk
        with self.assertRaises(CommandError):
            self.call(*command)
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        self.assertIn(
            f"{name}: acquired source year 2026 differs from requested 2027", operation.errors[0]
        )
        self.assert_year_warnings(operation)
        self.assertEqual((published_year(), BuildingDetail.objects.get().pk), candidates)

    def test_a_wrong_year_is_refused_after_an_import_of_another_scope(self):
        for name, other, scope in (
            ("Real Building Land", GIS_RUN, BUILDING_RUN),
            ("GIS Parcels", BUILDING_RUN, GIS_RUN),
        ):
            with self.subTest(name):
                self.publish_again()
                # Two of them, so that the record is more than one import back.
                for _ in range(2):
                    self.assertEqual(self.run_command(*other).status, "published")

                self.assert_refused(name, *scope, KEPT, "--year", "2027")

    def publish_again(self) -> None:
        self.assertEqual(
            self.run_command("etl_pipeline", "run", "--year", "2026").status, "published"
        )

    def test_a_placed_zip_does_not_take_the_year_of_the_download_it_replaced(self):
        self.run_command(*GIS_RUN)
        self.place_buildings(2025)

        operation = self.run_command(*BUILDING_RUN, KEPT)

        self.assert_published(operation, year=2026, area=AREAS[2025])
        self.assert_year_warnings(operation, buildings_warning(2026))
        self.assertNotIn("acquired_sources", operation.evidence)

        # Nor does it when an import of another scope kept the placed zip in between.
        self.run_command(*GIS_RUN)
        self.assert_year_warnings(self.run_command(*BUILDING_RUN, KEPT), buildings_warning(2026))

    def test_files_that_an_import_downloaded_give_no_warning(self):
        downloads = (("etl_pipeline", "run", "--year", "2026"), BUILDING_RUN, GIS_RUN)
        reuses = (
            (*BUILDING_RUN, KEPT),
            (*GIS_RUN, KEPT),
            ("etl_pipeline", "run", "--year", "2026", KEPT),
            ("etl_pipeline", "run", "--year", "2026", KEPT, "--dry-run"),
            ("import_building_data", KEPT, "--with-gis"),
        )
        for download in downloads:
            self.run_command(*download)
            for reuse in reuses:
                with self.subTest(download=download, reuse=reuse):
                    operation = self.run_command(*reuse)

                    self.assertIn(operation.status, ("published", "completed"))
                    self.assert_year_warnings(operation)

    def test_undated_parcels_keep_their_mark_after_an_import_of_another_scope(self):
        del self.site[self.url(2026, PARCELS)]
        self.assertTrue(self.parcels_unconfirmed(self.run_command(*GIS_RUN)))

        for between in ((), (BUILDING_RUN,)):
            with self.subTest(between=between):
                for command in between:
                    self.run_command(*command)

                operation = self.run_command(*GIS_RUN, KEPT)

                self.assertEqual(operation.status, "published")
                self.assertTrue(self.parcels_unconfirmed(operation))
                self.assert_year_warnings(operation)


class ExtractedFolderTests(UnrecordedYearTestCase):
    """Nothing but extracted folders: no import downloaded a zip, and nobody placed one."""

    def setUp(self):
        super().setUp()
        publish_baseline()

    def extract_only(self) -> None:
        """Leave each source's extracted folder, without its zip."""
        self.place("Real_acct_owner.zip", owners_zip(2026))
        self.place_buildings(2026)
        self.place("Parcels.zip", other_parcels_zip())
        self.call("etl_pipeline", "extract")
        for archive in (self.root / "downloads").glob("*.zip"):
            archive.unlink()

    def test_a_recovery_of_extracted_folders_gives_no_warning(self):
        self.extract_only()

        operation = self.run_command(
            "etl_pipeline", "run", KEPT, "--skip-extract", "--year", "2026"
        )

        self.assertEqual(operation.status, "published")
        self.assert_year_warnings(operation, *UNRECORDED_2026)

        recovery = self.recover(operation)

        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.assert_year_warnings(recovery)

    def test_a_source_without_any_file_has_no_year_to_warn_of(self):
        self.extract_only()
        for path in extracted(self.root, BUILDINGS).iterdir():
            path.unlink()
        extracted(self.root, BUILDINGS).rmdir()

        with self.assertRaises(CommandError):
            self.call("etl_pipeline", "run", KEPT, "--skip-extract", "--year", "2026")

        operation = self.last_operation()
        self.assertIn("Real Building Land: required files missing", operation.errors[0])
        self.assert_year_warnings(operation, parcels_warning(2026))
