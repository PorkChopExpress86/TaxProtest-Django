"""The import after a Harris import that lost its database session starts from its files (#408).

An older zip lies in the download folder, and HCAD posts a newer one. The import that loses its
session downloads the newer one. An operator then recovers the writer and imports again with
``--skip-download``.

``LostHeldImportTests`` instead follows the start-up check's advice after an import whose
candidate waits for review (#464).
"""

from __future__ import annotations

import os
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
from counties.harris.tests.hcad_imports import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    NEWER,
    OLDER,
    PARCELS,
    DefaultImportYearTestCase,
    buildings_zip,
    owners_zip,
    parcel_layer,
    parcels_zip,
    zipped,
)
from counties.harris.tests.jur_exempt_sources import (
    TAX_YEAR,
    stored,
    whole,
    write_archive,
    write_folder,
)


class LostHarrisSessionTestCase(DefaultImportYearTestCase, LostSessionAssertions):
    def lose_session(self, *command: str) -> ImportOperation:
        """Run a command whose session ends after its last commit. It must succeed."""
        with self.assertLogs(LOGGER, "WARNING") as logged, session_ends_before(LOCK_CHECK):
            self.call(*command)
        self.assertEqual([record.getMessage() for record in logged.records], [WARNING])
        return self.last_operation()


class LostHeldImportTests(LostHarrisSessionTestCase):
    """The published data lacks buildings, and the import that ends without its session needs a
    review, because it loses a home."""

    def test_following_the_start_up_check_publishes_the_import(self):
        PropertyRecord.objects.create(
            address="1 Lost St", account_number="LOST", is_residential=True, is_data_ready=True
        )
        self.place("Real_acct_owner.zip", owners_zip(2026))
        self.place("Real_building_land.zip", buildings_zip(2026))
        self.place("Parcels.zip", parcels_zip())
        os.environ["ETL_DATA_YEAR"] = "2026"
        operation = self.lose_session("import_all_data", "--skip-download")
        self.assertEqual(operation.status, "awaiting_review")
        candidate = ImportCandidate.objects.get(operation=operation)

        advice = self.call("check_and_import_data")[-1]

        self.assertEqual(self.last_operation(), operation)  # it started no import
        recovery = reverse("admin:data_importoperation_recover_writer", args=[operation.pk])
        page = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        self.assertIn(f"Recover the county writer in Django admin {recovery} first.", advice)
        self.assertIn(f"After that: Review it, then apply it in Django admin {page}.", advice)

        self.assertFalse(self.review_and_apply(candidate))
        self.recover_in_admin(operation)
        self.assertNotIn("county writer", self.call("check_and_import_data")[-1])
        self.assertTrue(self.review_and_apply(candidate))

    def review_and_apply(self, candidate: ImportCandidate) -> bool:
        """Approve and apply ``candidate`` in Django admin. Return whether it was published."""
        self.client.force_login(self.operator)
        review = reverse("admin:data_importcandidate_review", args=[candidate.pk])
        binding = self.client.get(review).context["form"]["binding"].value()
        for url, form in (
            (review, {"decision": "approved", "binding": binding}),
            (reverse("admin:data_importcandidate_apply", args=[candidate.pk]), {}),
        ):
            self.client.post(url, {"reason": "Lost home is expected", **form})
        candidate.refresh_from_db()
        return candidate.state == "published"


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
