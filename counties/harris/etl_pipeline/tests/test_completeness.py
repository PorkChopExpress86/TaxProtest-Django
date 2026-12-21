"""The Harris completeness check, asked a plan and judged by the report it returns."""

from decimal import Decimal

from django.test import TestCase

from counties.harris.etl_pipeline.completeness import (
    CompletenessFailure,
    check_harris_completeness,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.readiness import refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord

FULL = HarrisImportPlan.from_legacy_scope("full")
WITHOUT_GIS = HarrisImportPlan.from_legacy_scope("property-and-building")


class HarrisCompletenessCheckTests(TestCase):
    def ready_property(self, account_number="VALID001"):
        prop = PropertyRecord.objects.create(
            address="100 VALID ST",
            city="Houston",
            zipcode="77001",
            value=Decimal("250000"),
            account_number=account_number,
            owner_name="Valid Owner",
            assessed_value=Decimal("245000"),
            building_area=Decimal("2000"),
            land_area=Decimal("8000"),
            state_class="A1",
            is_residential=True,
            latitude=Decimal("29.7600000"),
            longitude=Decimal("-95.3700000"),
        )
        BuildingDetail.objects.create(
            property=prop,
            account_number=account_number,
            building_number=1,
            quality_code="C",
            condition_code="AV",
            year_built=2005,
            heat_area=Decimal("2000"),
            bedrooms=3,
            bathrooms=Decimal("2.0"),
            is_active=True,
        )
        refresh_property_readiness()
        return prop

    def without_coordinates(self, prop):
        prop.latitude = None
        prop.longitude = None
        prop.save(update_fields=["latitude", "longitude"])
        return prop

    def test_a_ready_residential_dataset_passes(self):
        self.ready_property()

        report = check_harris_completeness(FULL)

        self.assertTrue(report.passed)
        self.assertEqual(report.failures, ())

    def test_a_non_residential_row_fails(self):
        self.ready_property()
        PropertyRecord.objects.create(
            address="200 COMMERCIAL ST",
            account_number="NONRES001",
            state_class="F1",
            is_residential=False,
            latitude=Decimal("29.7610000"),
            longitude=Decimal("-95.3710000"),
        )

        report = check_harris_completeness(FULL)

        self.assertFalse(report.passed)
        self.assertEqual(
            report.failures,
            (
                CompletenessFailure(
                    "RESIDENTIAL", "1 non-residential properties remain in PropertyRecord"
                ),
            ),
        )
        self.assertEqual(
            report.failure_text, "1 non-residential properties remain in PropertyRecord"
        )

    def test_a_plan_without_the_gis_stage_ignores_missing_coordinates(self):
        self.without_coordinates(self.ready_property("NOGIS001"))
        refresh_property_readiness()

        report = check_harris_completeness(WITHOUT_GIS)

        self.assertTrue(report.passed)

    def test_a_coordinate_gap_within_tolerance_passes(self):
        # 199 located + 1 unlocated = 99.5% coverage, inside the 1.0% tolerance and the floor.
        for i in range(199):
            self.ready_property(f"OK{i:04d}")
        self.without_coordinates(self.ready_property("NOGIS"))

        report = check_harris_completeness(FULL)

        self.assertTrue(report.passed)

    def test_a_coordinate_gap_past_the_floor_fails(self):
        # 1 located + 1 unlocated = 50% coverage, past the tolerance and the 99.0% floor.
        self.ready_property("OK0001")
        self.without_coordinates(self.ready_property("NOGIS"))

        report = check_harris_completeness(FULL)

        self.assertEqual(
            report.failures,
            (
                CompletenessFailure(
                    "GIS",
                    "1 residential properties are missing GIS coordinates (50.00%) "
                    "— exceeds 1.0% tolerance",
                ),
                CompletenessFailure(
                    "GIS",
                    "Only 50.0% of residential properties have coordinates (below 99.0% floor)",
                ),
            ),
        )
