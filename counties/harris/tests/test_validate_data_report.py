"""Characterize what the Harris validation command prints and the failure text it raises.

These pins hold today's printed report, line for line with its style, and the exact
failure text before the completeness rule moves out of the command (#202, #203). They
pin current behaviour; they do not endorse it.
"""

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from counties.harris.etl_pipeline.readiness import refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord

RULE = "=" * 70


def success(text):
    return f"\x1b[32;1m{text}\x1b[0m"


def warning(text):
    return f"\x1b[33;1m{text}\x1b[0m"


def error(text):
    return f"\x1b[31;1m{text}\x1b[0m"


class ValidateDataReportTests(TestCase):
    def ready_property(self, account_number, *, quality_code="C"):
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
            quality_code=quality_code,
            condition_code="AV",
            year_built=2005,
            heat_area=Decimal("2000"),
            bedrooms=3,
            bathrooms=Decimal("2.0"),
            is_active=True,
        )
        refresh_property_readiness()
        return prop

    def non_residential_property(self, account_number):
        return PropertyRecord.objects.create(
            address="200 COMMERCIAL ST",
            city="Houston",
            zipcode="77002",
            value=Decimal("500000"),
            account_number=account_number,
            owner_name="Commercial Owner",
            assessed_value=Decimal("480000"),
            building_area=Decimal("5000"),
            land_area=Decimal("12000"),
            state_class="F1",
            is_residential=False,
            latitude=Decimal("29.7610000"),
            longitude=Decimal("-95.3710000"),
        )

    def without_coordinates(self, prop):
        prop.latitude = None
        prop.longitude = None
        prop.save(update_fields=["latitude", "longitude"])

    def call(self):
        output = StringIO()
        call_command("validate_data", stdout=output, force_color=True)
        return output.getvalue().splitlines()

    def call_failing(self):
        output = StringIO()
        with self.assertRaises(CommandError) as raised:
            call_command("validate_data", stdout=output, force_color=True)
        return str(raised.exception), output.getvalue().splitlines()

    def test_prints_full_report_for_a_passing_dataset(self):
        self.ready_property("VALID001")

        self.assertEqual(
            self.call(),
            [
                success(RULE),
                success("  DATABASE INTEGRITY VALIDATION"),
                success(RULE),
                "",
                "  Properties :          1",
                "  Residential:          1",
                "  Ready      :          1",
                "  Buildings  :          1",
                "  Features   :          0",
                "",
                "  [PropertyRecord residential readiness]",
                success("    ✓ All properties have an HCAD state class"),
                success("    ✓ PropertyRecord contains residential-only rows"),
                success("    ✓ All residential properties have an active building record"),
                success("    ✓ All residential properties have populated bedroom/bathroom counts"),
                success("    ✓ All residential properties have GIS coordinates"),
                success("    ✓ All residential properties are marked data-ready"),
                "",
                "  [Duplicate PropertyRecords (by account_number)]",
                success("    ✓ No duplicate account_numbers found"),
                "",
                "  [Duplicate BuildingDetails (by account + building_number)]",
                success("    ✓ No duplicate buildings found"),
                "",
                "  [Duplicate ExtraFeatures (by account + code + number + source ordinal)]",
                success("    ✓ No duplicate features found"),
                "",
                "  [BuildingDetail completeness (active records)]",
                success("    ✓ Bedrooms: 100.0% populated (0 missing)"),
                success("    ✓ Bathrooms: 100.0% populated (0 missing)"),
                success("    ✓ Quality Code: 100.0% populated (0 missing)"),
                success("    ✓ Heat Area: 100.0% populated (0 missing)"),
                "",
                "  [Orphaned records (FK integrity)]",
                success("    ✓ No orphaned BuildingDetail records"),
                success("    ✓ No orphaned ExtraFeature records"),
                "",
                "  [GIS coordinate coverage]",
                success("    ✓ 100.0% of residential properties have coordinates (1/1)"),
                "",
                RULE,
                success("  ✅ ALL CHECKS PASSED"),
                RULE,
            ],
        )

    def test_prints_full_report_and_summary_for_a_failing_dataset(self):
        self.ready_property("VALID001")
        self.ready_property("NOQUAL01", quality_code="")
        self.non_residential_property("NONRES001")

        message, lines = self.call_failing()

        self.assertEqual(message, "1 non-residential properties remain in PropertyRecord")
        self.assertEqual(
            lines,
            [
                success(RULE),
                success("  DATABASE INTEGRITY VALIDATION"),
                success(RULE),
                "",
                "  Properties :          3",
                "  Residential:          2",
                "  Ready      :          2",
                "  Buildings  :          2",
                "  Features   :          0",
                "",
                "  [PropertyRecord residential readiness]",
                success("    ✓ All properties have an HCAD state class"),
                error("    ✗ 1 non-residential properties remain in PropertyRecord"),
                success("    ✓ All residential properties have an active building record"),
                success("    ✓ All residential properties have populated bedroom/bathroom counts"),
                success("    ✓ All residential properties have GIS coordinates"),
                success("    ✓ All residential properties are marked data-ready"),
                "",
                "  [Duplicate PropertyRecords (by account_number)]",
                success("    ✓ No duplicate account_numbers found"),
                "",
                "  [Duplicate BuildingDetails (by account + building_number)]",
                success("    ✓ No duplicate buildings found"),
                "",
                "  [Duplicate ExtraFeatures (by account + code + number + source ordinal)]",
                success("    ✓ No duplicate features found"),
                "",
                "  [BuildingDetail completeness (active records)]",
                success("    ✓ Bedrooms: 100.0% populated (0 missing)"),
                success("    ✓ Bathrooms: 100.0% populated (0 missing)"),
                warning("    ⚠ Quality Code: 50.0% populated (1 missing)"),
                success("    ✓ Heat Area: 100.0% populated (0 missing)"),
                "",
                "  [Orphaned records (FK integrity)]",
                success("    ✓ No orphaned BuildingDetail records"),
                success("    ✓ No orphaned ExtraFeature records"),
                "",
                "  [GIS coordinate coverage]",
                success("    ✓ 100.0% of residential properties have coordinates (2/2)"),
                "",
                RULE,
                error("  VALIDATION FAILED — 1 issue(s)"),
                error("    [RESIDENTIAL] 1 non-residential properties remain in PropertyRecord"),
                RULE,
            ],
        )

    def test_coordinate_gap_past_the_floor_fails_under_both_thresholds_in_order(self):
        # 1 located + 1 unlocated residential property = 50% coverage, past the 1.0% building
        # tolerance and the 99.0% GIS floor.
        self.ready_property("OK0001")
        self.without_coordinates(self.ready_property("NOGIS"))
        tolerance = (
            "1 residential properties are missing GIS coordinates (50.00%) — exceeds 1.0% tolerance"
        )
        floor = "Only 50.0% of residential properties have coordinates (below 99.0% floor)"

        message, lines = self.call_failing()

        self.assertEqual(message, f"{tolerance}; {floor}")
        self.assertEqual(
            lines[-5:],
            [
                RULE,
                error("  VALIDATION FAILED — 2 issue(s)"),
                error(f"    [GIS] {tolerance}"),
                error(f"    [GIS] {floor}"),
                RULE,
            ],
        )
