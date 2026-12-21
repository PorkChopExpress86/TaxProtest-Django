"""The validate_data command's skip flags decide which completeness checks it fails on."""

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from counties.harris.etl_pipeline.readiness import refresh_property_readiness
from counties.harris.models import BuildingDetail, PropertyRecord


class ValidateDataSkipFlagTests(TestCase):
    def residential_property(self, account_number):
        return PropertyRecord.objects.create(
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

    def ready_property(self, account_number):
        prop = self.residential_property(account_number)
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

    def validate(self, **options):
        call_command("validate_data", stdout=StringIO(), **options)

    def test_skip_gis_checks_passes_a_coordinate_gap_past_the_floor(self):
        # 1 located + 1 unlocated residential property = 50% coverage, below the 99.0% floor.
        self.ready_property("OK0001")
        unlocated = self.ready_property("NOGIS")
        unlocated.latitude = None
        unlocated.longitude = None
        unlocated.save(update_fields=["latitude", "longitude"])
        refresh_property_readiness()

        self.validate(skip_gis_checks=True)

    def test_skip_building_checks_passes_a_property_with_no_active_building(self):
        self.ready_property("OK0001")
        self.residential_property("NOBLDG")
        refresh_property_readiness()

        with self.assertRaises(CommandError):
            self.validate()

        self.validate(skip_building_checks=True)

    def test_verbose_is_an_unknown_option(self):
        with self.assertRaisesMessage(CommandError, "unrecognized arguments: --verbose"):
            call_command("validate_data", "--verbose", stdout=StringIO())
