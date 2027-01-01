"""Pools, garages and carports count in the comparisons of Brazos and Brazoria (#627)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazoria import models as brazoria
from counties.brazoria.adapter import adapter as brazoria_adapter
from counties.brazoria.tests.test_pages import seed_report_ready as seed_brazoria
from counties.brazos import models as brazos
from counties.brazos.adapter import adapter as brazos_adapter
from counties.common.tests.test_shared_pages import brazos_report_ready_subject as seed_brazos

SUBJECT = "000000010013"
HOMES = ["000000020001", "000000020002", "000000020003"]
MAIN_HOUSE, OTHER_BUILDING = "000000000001", "000000000002"
#: Eleven kinds of feature, one more than the page names.
CUT_AFTER_TEN = (
    "Balcony",
    "Cabana",
    "Canopy",
    "Deck",
    "Dock",
    "Elevator",
    "Fireplace",
    "Generator",
    "Hot Tub",
    "Patio",
    "Workshop",
)
#: Ten kinds of feature that sort before a carport.
BEFORE_CARPORT = (
    "Alcove",
    "Arbor",
    "Atrium",
    "Balcony",
    "Barbecue",
    "Boat Lift",
    "Built-ins",
    "Cabana",
    "Canopy",
    "Card Room",
)


@dataclass(frozen=True)
class County:
    adapter: Any
    models: Any
    seed: Callable[[], None]
    #: Every description that counts, by its amenity, and some that do not.
    pools: tuple[str, ...]
    garages: tuple[str, ...]
    carports: tuple[str, ...]
    others: tuple[str, ...]

    @property
    def slug(self) -> str:
        return self.adapter.profile.slug


COUNTIES = (
    County(
        brazos_adapter,
        brazos,
        seed_brazos,
        ("SWIMMING POOL",),
        ("ATTACHED GARAGE", "DETACHED GARAGE", "DETACHED GARAGE/SHOP", "ENCLOSED GARAGE"),
        ("CARPORT",),
        ("COMMERCIAL POOL", "PARKING GARAGE", "SERVICE REPAIR GARAGE", "GUNITE POOL"),
    ),
    County(
        brazoria_adapter,
        brazoria,
        seed_brazoria,
        (
            "GUNITE POOL",
            "REINFORCED CONC POOL",
            "FIBERGLASS POOL",
            "PLASTIC LINER POOL",
            "PRE-FAB POOL",
        ),
        ("BRICK GARAGE", "FRAME GARAGE", "DETACHED FRAME GARAGE", "DETACHED BRICK GARAGE"),
        ("CARPORT", "COV PATIO/CARPORT (MH)"),
        ("SWIMMING POOL", "COMMERCIAL POOL", "PARKING GARAGE", "SERVICE REPAIR GARAGE"),
    ),
)


class AmenityTests(TestCase):
    def each_county(self):
        for county in COUNTIES:
            with self.subTest(county.slug):
                county.seed()
                county.models.PropertyExtraFeature.objects.all().delete()
                for prop_id in (SUBJECT, *HOMES):
                    county.models.PropertyImprovement.objects.get_or_create(
                        prop_id=prop_id,
                        tax_year=2025,
                        imp_id=MAIN_HOUSE,
                        defaults={"improvement_type": "R", "year_built": 1980},
                    )
                    county.models.PropertyBuildingCharacteristic.objects.get_or_create(
                        prop_id=prop_id, tax_year=2025, imp_id=MAIN_HOUSE, defaults={"bedrooms": 3}
                    )
                yield county

    @staticmethod
    def add(
        county: County, prop_id: str, *rows: str, imp_id: str = MAIN_HOUSE, year: int = 2025
    ) -> None:
        details = county.models.PropertyImprovementDetail.objects
        for row in rows:
            details.create(
                prop_id=prop_id,
                imp_id=imp_id,
                tax_year=year,
                detail_seq=100 + details.count(),
                detail_description=row,
            )

    @staticmethod
    def add_feature(county: County, prop_id: str, name: str) -> None:
        county.models.PropertyExtraFeature.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            imp_id=MAIN_HOUSE,
            detail_seq=1,
            feature_type=name,
            feature_value="2",
        )

    @staticmethod
    def clear(county: County) -> None:
        county.models.PropertyImprovementDetail.objects.filter(detail_seq__gte=100).delete()

    @staticmethod
    def leave_only_the_land(county: County, **account: Any) -> None:
        """Take the building facts and the given account facts from every property."""
        county.models.PropertyBuildingCharacteristic.objects.all().delete()
        county.models.PropertyImprovement.objects.all().delete()
        county.models.PropertyAccount.objects.update(**account)
        county.models.PropertyLand.objects.all().delete()
        for prop_id in (SUBJECT, *HOMES):
            county.models.PropertyLand.objects.create(
                prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal("0.25")
            )

    def comps(self, county: County) -> dict[str, Any]:
        found = county.adapter.find_comps(
            SUBJECT, max_distance_miles=5.0, max_results=10, min_score=0.0
        )
        self.assertEqual(sorted(comp.key for comp in found), HOMES)
        return {comp.key: comp for comp in found}

    def points(self, county: County) -> list[float | None]:
        """The points for features of the three homes."""
        comps = self.comps(county)
        return [
            part.points
            for home in HOMES
            for part in comps[home].score_breakdown
            if part.name == "features"
        ]

    def test_the_points_are_the_share_of_common_amenities(self):
        for county in self.each_county():
            pool, garage = county.pools[0], county.garages[0]
            self.add(county, SUBJECT, pool, garage)
            self.add(county, HOMES[0], garage)
            self.add(county, HOMES[2], pool, garage)
            self.assertEqual(self.points(county), [2.0, 0.0, 4.0])

    def test_every_kind_of_an_amenity_is_the_same_amenity(self):
        for county in self.each_county():
            for kinds in (county.pools, county.garages, county.carports):
                for kind in kinds:
                    with self.subTest(kind):
                        self.clear(county)
                        self.add(county, SUBJECT, kinds[0])
                        self.add(county, HOMES[0], kind, kind)
                        self.assertEqual(self.points(county), [4.0, 0.0, 0.0])

    def test_an_amenity_of_any_improvement_of_the_home_in_the_year_counts(self):
        for county in self.each_county():
            self.add(county, SUBJECT, county.pools[0])
            self.add(county, HOMES[0], county.pools[0], imp_id=OTHER_BUILDING)
            self.add(county, HOMES[1], county.pools[0], year=2024)
            self.assertEqual(self.points(county), [4.0, 0.0, 0.0])

    def test_other_descriptions_neither_count_nor_show(self):
        for county in self.each_county():
            for home in (SUBJECT, *HOMES):
                self.add(county, home, *county.others)
            self.assertEqual(self.points(county), [None] * 3)
            self.assertEqual(self.comps(county)[HOMES[0]].features, "None")
            self.assertEqual(county.adapter.get_subject(SUBJECT).features, "None")

    def test_the_page_names_each_amenity_once(self):
        for county in self.each_county():
            for home in (SUBJECT, HOMES[0]):
                self.add(county, home, county.pools[0], *county.garages[:2])
            url = reverse(county.adapter.profile.url_name("similar_properties"), args=[SUBJECT])
            self.assertEqual(county.adapter.get_subject(SUBJECT).features, "Garage, Pool")
            self.assertEqual(self.comps(county)[HOMES[0]].features, "Garage, Pool")
            # The subject's card, its row and the row of the home.
            self.assertContains(self.client.get(url), "Garage, Pool", count=3)

    def test_other_features_do_not_push_an_amenity_from_the_page(self):
        for county in self.each_county():
            for home in (SUBJECT, HOMES[0]):
                self.add(county, home, county.pools[0], county.garages[0])
                for name in CUT_AFTER_TEN:
                    self.add_feature(county, home, name)
            url = reverse(county.adapter.profile.url_name("similar_properties"), args=[SUBJECT])
            # The limit of ten holds for the rows of the attribute file.
            text = (
                "Balcony (2), Cabana (2), Canopy (2), Deck (2), Dock (2), Elevator (2), "
                "Fireplace (2), Garage, Generator (2), Hot Tub (2), Patio (2), Pool, +1 more"
            )
            self.assertEqual(self.comps(county)[HOMES[0]].features, text)
            self.assertContains(self.client.get(url), text)

    def test_a_carport_of_both_sources_is_one_carport(self):
        """Only the attribute file of Brazos has carports."""
        for county in self.each_county():
            if county.slug != "brazos":
                continue
            self.add(county, SUBJECT, county.carports[0])
            self.add_feature(county, HOMES[0], "Carport")
            self.add(county, HOMES[0], county.carports[0])
            self.add_feature(county, HOMES[1], "Carport")
            self.assertEqual(self.points(county), [4.0, 4.0, 0.0])
            self.assertEqual(self.comps(county)[HOMES[0]].features, "Carport (2)")
            # Ten labels come before it, so the limit cuts the feature row of the comparable.
            for name in BEFORE_CARPORT:
                self.add_feature(county, HOMES[0], name)
            text = ", ".join(f"{name} (2)" for name in BEFORE_CARPORT) + ", Carport"
            self.assertEqual(self.comps(county)[HOMES[0]].features, text)
            # Another kind that the limit cuts is named nowhere, so it alone counts as left out.
            self.add_feature(county, HOMES[0], "Dock")
            self.assertEqual(self.comps(county)[HOMES[0]].features, f"{text}, +1 more")

    def test_amenities_do_not_count_when_only_the_land_is_compared(self):
        for county in self.each_county():
            for home in (SUBJECT, *HOMES):
                self.add(county, home, county.carports[0])
            self.leave_only_the_land(county, living_area=None)
            self.assertEqual(self.points(county), [None] * 3)
            # The rows of the attribute file still do.
            for home in (SUBJECT, HOMES[0]):
                self.add_feature(county, home, "Fireplace")
            self.assertEqual(self.points(county), [10.0, 0.0, 0.0])

    def test_readiness_does_not_see_them(self):
        """For readiness, a home with a living area and one more fact is compared by its land.

        Two would do. Brazoria scores by the same rule. Brazos scores by land here because no home
        has a characteristics row.
        """
        for county in self.each_county():
            self.leave_only_the_land(county, class_code="", year_built=None)
            before = [county.adapter.capabilities(home) for home in (SUBJECT, HOMES[0])]
            for home in (SUBJECT, HOMES[0]):
                self.add(county, home, county.pools[0], county.garages[0])
            after = [county.adapter.capabilities(home) for home in (SUBJECT, HOMES[0])]
            self.assertEqual(after, before)
            self.assertEqual(self.points(county), [None] * 3)

    def test_the_queries_do_not_grow_with_the_homes(self):
        for county in self.each_county():
            self.add(county, SUBJECT, county.pools[0])
            counts = []
            for home in HOMES[:2]:
                self.add(county, home, county.pools[0], county.garages[0])
                with CaptureQueriesContext(connection) as queries:
                    self.comps(county)
                counts.append(len(queries))
            self.assertEqual(counts[0], counts[1])
