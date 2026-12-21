"""The Harris completeness check, asked a plan and judged by the report it returns."""

import importlib.util
import os
import sys
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from counties.harris.etl_pipeline import completeness
from counties.harris.etl_pipeline.completeness import (
    CompletenessFailure,
    CompletenessLineLevel,
    check_harris_completeness,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.readiness import refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord

FULL = HarrisImportPlan.from_legacy_scope("full")
WITHOUT_GIS = HarrisImportPlan.from_legacy_scope("property-and-building")
PLANS_WITH_THE_BUILDING_STAGE = (
    "building-only",
    "property-and-building",
    "building-and-gis",
    "full",
)
PLANS_WITHOUT_THE_BUILDING_STAGE = ("property-only", "gis-only", "property-and-gis")
NOT_READY_PAST_TOLERANCE = CompletenessFailure(
    "READINESS",
    "1 residential properties are not data-ready (2.00%) — exceeds 1.0% tolerance",
)


def completeness_record(category, metric, missing, total, shortfall, tolerance, outcome):
    """One stored ``completeness`` evidence record, written out in full."""
    return {
        "category": category,
        "metric": metric,
        "missing": missing,
        "total": total,
        "shortfall_pct": shortfall,
        "tolerance_pct": tolerance,
        "outcome": outcome,
    }


def freshly_imported_check():
    """A new copy of the check module, imported now, under whatever environment is set."""
    name = "counties.harris.etl_pipeline._completeness_fresh_copy"
    spec = importlib.util.spec_from_file_location(name, completeness.__file__)
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up while the class body runs.
    with mock.patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module.check_harris_completeness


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

    def two_percent_not_ready(self):
        """50 complete residential properties, one of them marked not data-ready."""
        for i in range(50):
            self.ready_property(f"R{i:04d}")
        PropertyRecord.objects.filter(account_number="R0000").update(is_data_ready=False)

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

    def coordinate_lines(self, report):
        """The report's coordinate results: every non-heading line about coordinates."""
        return [
            line.text
            for line in report.lines
            if line.level is not CompletenessLineLevel.PLAIN and "coordinate" in line.text
        ]

    def test_a_plan_without_the_gis_stage_runs_no_coordinate_check(self):
        self.without_coordinates(self.ready_property("NOGIS001"))
        refresh_property_readiness()

        report = check_harris_completeness(WITHOUT_GIS)

        self.assertTrue(report.passed)
        self.assertEqual(self.coordinate_lines(report), [])

    def test_a_coordinate_gap_within_tolerance_passes_with_one_coverage_line(self):
        # 199 located + 1 unlocated = 99.5% coverage, above the 99.0% floor.
        for i in range(199):
            self.ready_property(f"OK{i:04d}")
        self.without_coordinates(self.ready_property("NOGIS"))

        report = check_harris_completeness(FULL)

        self.assertTrue(report.passed)
        self.assertEqual(
            self.coordinate_lines(report),
            [
                "    ⚠ 99.50% of residential properties have coordinates (199/200) "
                "— within tolerance (>= 99.0%)"
            ],
        )

    def test_a_coordinate_gap_past_the_floor_fails_once_at_the_floor(self):
        # 197 located + 3 unlocated = 98.5% coverage, below the 99.0% floor.
        for i in range(197):
            self.ready_property(f"OK{i:04d}")
        for i in range(3):
            self.without_coordinates(self.ready_property(f"NOGIS{i}"))

        report = check_harris_completeness(FULL)

        self.assertEqual(
            report.failures,
            (
                CompletenessFailure(
                    "GIS",
                    "Only 98.50% of residential properties have coordinates (below 99.0% floor)",
                ),
            ),
        )

    def test_a_validate_environment_variable_does_not_loosen_a_tolerance(self):
        self.two_percent_not_ready()

        with mock.patch.dict(os.environ, {"VALIDATE_MAX_NOT_READY_PCT": "50"}):
            report = freshly_imported_check()(FULL)

        self.assertEqual(
            [(failure.category, failure.message) for failure in report.failures],
            [(NOT_READY_PAST_TOLERANCE.category, NOT_READY_PAST_TOLERANCE.message)],
        )

    def test_two_active_buildings_with_one_account_and_no_building_number_fail(self):
        prop = self.ready_property("DUP0001")
        for _ in range(2):
            BuildingDetail.objects.create(
                property=prop,
                account_number="DUP0001",
                building_number=None,
                quality_code="C",
                heat_area=Decimal("2000"),
                bedrooms=3,
                bathrooms=Decimal("2.0"),
                is_active=True,
            )

        report = check_harris_completeness(FULL)

        self.assertEqual(
            report.failures,
            (
                CompletenessFailure(
                    "DUPLICATE", "1 (account, building_number) pairs have duplicates"
                ),
            ),
        )

    def readiness_lines(self, report):
        return [line.text for line in report.lines if "data-ready" in line.text]

    def test_a_plan_with_the_building_stage_fails_on_readiness_past_tolerance(self):
        self.two_percent_not_ready()

        for scope in PLANS_WITH_THE_BUILDING_STAGE:
            with self.subTest(scope):
                report = check_harris_completeness(HarrisImportPlan.from_legacy_scope(scope))

                self.assertEqual(report.failures, (NOT_READY_PAST_TOLERANCE,))

    def test_a_plan_without_the_building_stage_only_reports_readiness(self):
        self.two_percent_not_ready()

        for scope in PLANS_WITHOUT_THE_BUILDING_STAGE:
            with self.subTest(scope):
                report = check_harris_completeness(HarrisImportPlan.from_legacy_scope(scope))

                self.assertTrue(report.passed)
                self.assertEqual(
                    self.readiness_lines(report),
                    ["    ⚠ 49/50 residential properties are currently marked data-ready"],
                )

    def test_the_warning_only_readiness_line_counts_residential_properties_only(self):
        self.two_percent_not_ready()
        PropertyRecord.objects.create(
            address="200 COMMERCIAL ST",
            account_number="NONRES001",
            state_class="F1",
            is_residential=False,
            is_data_ready=True,
        )

        report = check_harris_completeness(HarrisImportPlan.from_legacy_scope("property-only"))

        self.assertEqual(
            self.readiness_lines(report),
            ["    ⚠ 49/50 residential properties are currently marked data-ready"],
        )

    def test_the_report_records_every_tiered_result_in_report_order(self):
        self.ready_property("OK0001")
        self.ready_property("NOQUAL").buildings.update(quality_code="")

        report = check_harris_completeness(FULL)

        building, rooms = "residential properties have no active building", (
            "residential properties are missing bedroom/bathroom data"
        )
        self.assertEqual(
            report.evidence(),
            [
                completeness_record("BUILDINGS", building, 0, 2, 0.0, 1.0, "pass"),
                completeness_record("ROOMS", rooms, 0, 2, 0.0, 1.0, "pass"),
                completeness_record(
                    "READINESS", "residential properties are not data-ready", 0, 2, 0.0, 1.0, "pass"
                ),
                completeness_record("COMPLETENESS", "Bedrooms", 0, 2, 0.0, 50.0, "pass"),
                completeness_record("COMPLETENESS", "Bathrooms", 0, 2, 0.0, 50.0, "pass"),
                completeness_record(
                    "COMPLETENESS", "Quality Code", 1, 2, 50.0, 50.0, "within_tolerance"
                ),
                completeness_record("COMPLETENESS", "Heat Area", 0, 2, 0.0, 50.0, "pass"),
                completeness_record(
                    "GIS",
                    "residential properties have coordinates",
                    0,
                    2,
                    0.0,
                    1.0,
                    "pass",
                ),
            ],
        )

    def test_records_carry_the_outcome_the_check_classified(self):
        for i in range(198):
            self.ready_property(f"OK{i:04d}")
        self.without_coordinates(self.ready_property("NOGIS0"))
        self.without_coordinates(self.ready_property("NOGIS1"))
        self.without_coordinates(self.ready_property("NOGIS2"))

        report = check_harris_completeness(FULL)

        self.assertEqual(
            report.evidence()[-1],
            completeness_record(
                "GIS",
                "residential properties have coordinates",
                3,
                201,
                1.4925,
                1.0,
                "fail",
            ),
        )

    def test_a_plan_without_the_building_stage_records_readiness_without_a_tolerance(self):
        self.two_percent_not_ready()

        report = check_harris_completeness(HarrisImportPlan.from_legacy_scope("property-only"))

        self.assertEqual(
            report.evidence(),
            [
                completeness_record(
                    "READINESS",
                    "residential properties are not data-ready",
                    1,
                    50,
                    2.0,
                    None,
                    "within_tolerance",
                )
            ],
        )
