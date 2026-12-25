"""The import after a Harris import that lost its database session starts from its files (#408).

An older zip lies in the download folder, and HCAD posts a newer one. The import that loses its
session downloads the newer one. An operator then recovers the writer and imports again with
``--skip-download``.
"""

from __future__ import annotations

from datetime import datetime

from django.urls import reverse

from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tests.lost_session import (
    LOCK_CHECK,
    LOGGER,
    WARNING,
    LostSessionAssertions,
    session_ends_before,
)
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tests.jur_exempt_sources import (
    TAX_YEAR,
    stored,
    whole,
    write_archive,
    write_folder,
)
from counties.harris.tests.test_default_import_year import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    PARCELS,
    DefaultImportYearTestCase,
    buildings_zip,
    zipped,
)
from counties.harris.tests.test_load_gis_data import NEWER, OLDER, parcel_layer


class LostHarrisSessionTestCase(DefaultImportYearTestCase, LostSessionAssertions):
    def lose_session(self, *command: str) -> ImportOperation:
        """Run a command whose session ends after its last commit. It must succeed."""
        with self.assertLogs(LOGGER, "WARNING") as logged, session_ends_before(LOCK_CHECK):
            self.call(*command)
        self.assertEqual([record.getMessage() for record in logged.records], [WARNING])
        return self.last_operation()


class LostParcelImportTests(LostHarrisSessionTestCase):
    def test_the_next_import_loads_the_newer_parcels(self):
        PropertyRecord.objects.create(address="1 A St", account_number=ACCOUNT, is_residential=True)
        self.place("Parcels.zip", zipped(parcel_layer(OLDER)))
        posted = self.url(datetime.now().year, PARCELS)
        self.site[posted] = zipped(parcel_layer(NEWER))

        operation = self.lose_session("load_gis_data")

        self.assert_ended(operation, "completed_with_warnings")
        self.assertIs(operation.evidence["committed"], True)
        self.assertEqual(operation.evidence["records_updated"], 1)
        self.assertEqual(operation.evidence["sources"][0]["source_url"], posted)
        self.assertEqual(len(operation.evidence["retained_source_digests"]), 2)
        self.assert_recovery_required(operation)
        PropertyRecord.objects.update(longitude=None)

        self.call("load_gis_data", "--skip-download")

        following = self.last_operation()
        self.assertEqual((following.status, following.warnings), ("completed", []))
        self.assertAlmostEqual(float(PropertyRecord.objects.get().longitude), NEWER, places=4)


class LostJurisdictionImportTests(LostHarrisSessionTestCase):
    def test_the_import_ends_with_its_evidence(self):
        downloads = self.root / "downloads"
        downloads.mkdir(exist_ok=True)
        write_archive(downloads / "Real_jur_exempt.zip", "newer")
        folder = write_folder(self.root / "by-hand", "newer")
        for flags in ((), ("--keep-extracted",), ("--path", str(folder))):
            with self.subTest(flags):
                operation = self.lose_session(
                    "import_hcad_jur_exempt", "--tax-year", str(TAX_YEAR), "--all-accounts", *flags
                )

                self.assertEqual(stored(), whole("newer"))
                self.assert_ended(operation, "completed_with_warnings")
                self.assertTrue(operation.evidence["sources"])
                self.assertEqual("source_archive" in operation.evidence, "--path" not in flags)
                self.assert_recovery_required(operation)


class LostBuildingImportTests(LostHarrisSessionTestCase):
    """2026 is published first. Each zip has another living area, so the published one names it."""

    command = ("etl_pipeline", "run", "--scope", "building-only")

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()
        self.place("Real_building_land.zip", buildings_zip(2025))
        self.site[self.url(2026, BUILDINGS)] = buildings_zip(2027)

    def lose_import(self, status: str, *flags: str, published: int) -> ImportOperation:
        operation = self.lose_session(*self.command, *flags)
        self.assert_ended(operation, status)
        self.assertEqual(len(operation.evidence["retained_source_digests"]), 2)
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[published])
        self.assert_recovery_required(operation)
        return operation

    def assert_the_next_import_publishes_the_newer_buildings(self) -> None:
        self.call(*self.command, "--skip-download")

        following = self.last_operation()
        self.assertEqual((following.status, following.warnings), ("published", []))
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2027])

    def test_after_an_import_that_published(self):
        self.lose_import("published", published=2027)

        self.assert_the_next_import_publishes_the_newer_buildings()

    def test_after_an_import_whose_prepared_candidate_is_applied_later(self):
        prepared = self.lose_import("prepared", "--prepare-only", published=2026)
        candidate = ImportCandidate.objects.get(operation=prepared)
        url = reverse("admin:data_importcandidate_apply", args=[candidate.pk])
        self.client.post(url, {"reason": "Publish the prepared buildings"})
        self.assertEqual(BuildingDetail.objects.get().heat_area, AREAS[2027])

        self.assert_the_next_import_publishes_the_newer_buildings()

    def test_after_a_dry_run(self):
        self.lose_import("completed", "--dry-run", published=2026)

        self.assert_the_next_import_publishes_the_newer_buildings()
