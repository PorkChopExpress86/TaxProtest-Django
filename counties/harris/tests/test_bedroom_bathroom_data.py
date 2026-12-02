"""Regression tests for bedroom/bathroom data sourcing and rendering."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.test import Client, TestCase

from counties.harris.models import BuildingDetail, PropertyRecord

TEST_ACCOUNT = "1074380000028"


def create_property_with_building(
    *,
    property_overrides: dict[str, Any] | None = None,
    building_overrides: dict[str, Any] | None = None,
) -> tuple[PropertyRecord, BuildingDetail]:
    """Create a PropertyRecord plus one BuildingDetail for test isolation."""

    property_defaults: dict[str, Any] = {
        "address": "16213 Wall St",
        "city": "Houston",
        "zipcode": "77040",
        "value": Decimal("325000"),
        "source_url": "https://example.com/property",
        "account_number": TEST_ACCOUNT,
        "owner_name": "DOE JOHN",
        "assessed_value": Decimal("315000"),
        "building_area": Decimal("2500"),
        "land_area": Decimal("9000"),
        "street_number": "16213",
        "street_name": "WALL",
    }
    if property_overrides:
        property_defaults.update(property_overrides)

    property_record = PropertyRecord.objects.create(**property_defaults)

    building_defaults: dict[str, Any] = {
        "property": property_record,
        "account_number": property_record.account_number,
        "building_number": 1,
        "building_type": "A1",
        "quality_code": "A",
        "heat_area": Decimal("2400"),
        "bedrooms": 4,
        "bathrooms": Decimal("2.5"),
        "half_baths": 1,
        "is_active": True,
    }
    if building_overrides:
        building_defaults.update(building_overrides)

    building = BuildingDetail.objects.create(**building_defaults)

    return property_record, building


class ViewDisplayTest(TestCase):
    """Verify the index view renders bedroom/bathroom counts."""

    @classmethod
    def setUpTestData(cls) -> None:
        # Search lists only queryable records, so the property must be residential and data-ready.
        cls.property, cls.building = create_property_with_building(
            property_overrides={"is_residential": True, "is_data_ready": True}
        )

    def test_index_view_displays_bedrooms_bathrooms(self) -> None:
        client = Client()
        response = client.get(
            "/",
            {
                "address": "16213",
                "street_name": "Wall",
                "zip_code": "77040",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["filters_applied"])

        results = response.context["results"]
        self.assertEqual(len(results), 1)
        result = results[0]

        self.assertEqual(result["account_number"], TEST_ACCOUNT)
        self.assertEqual(result["bedrooms"], 4)
        self.assertAlmostEqual(float(result["bathrooms"]), 2.5)
