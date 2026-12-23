"""The shared nearest-properties search, through both counties' public searches.

The search tries ``NEARBY_FIRST_SEARCH_MILES`` before the full radius. That is a shortcut
only: each test compares it with one search of the full radius, in a place dense enough to
fill the cap from the first search and in one that is not.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from functools import partial
from unittest import mock

from django.db import connection
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from counties.brazos.models import PropertyAccount
from counties.brazos.similarity import find_similar_properties as find_similar_brazos
from counties.common.similarity_math import nearby_properties
from counties.common.tests.similarity_scenarios import (
    BRAZOS_LAT,
    BRAZOS_LON,
    BRAZOS_TAX_YEAR,
    HARRIS_LAT,
    HARRIS_LON,
    brazos_property,
    harris_property,
)
from counties.harris.models import PropertyRecord
from counties.harris.similarity import find_similar_properties as find_similar_harris

MATH = "counties.common.similarity_math"
CAP = 4
RADIUS = 10.0

# Miles north of the subject; the first search covers 2.
DENSE = (0.3, 0.6, 0.9, 1.2, 1.5, 1.8, 3.0, 9.0)
FILLS_THE_CAP_EXACTLY = (0.3, 0.6, 0.9, 1.9, 2.1, 9.0)
ONE_SHORT_OF_THE_CAP = (0.3, 0.6, 1.9, 2.1, 5.0, 9.0, 11.0)
RURAL = (4.0, 6.0, 9.0, 11.0)
PLACES = {
    "dense": DENSE,
    "fills the cap exactly": FILLS_THE_CAP_EXACTLY,
    "one short of the cap": ONE_SHORT_OF_THE_CAP,
    "rural": RURAL,
}


def _harris_home(key: str, miles_north: float, *, bedrooms: int = 4) -> None:
    harris_property(key, lat_offset=f"{miles_north / 69:.7f}", building={"bedrooms": bedrooms})


def _brazos_home(key: str, miles_north: float, *, bedrooms: int = 4) -> None:
    brazos_property(
        key,
        lat_offset=f"{miles_north / 69:.7f}",
        improvements=({"year_built": 2005, "building": {"bedrooms": bedrooms}},),
    )


HOMES: dict[str, Callable[..., None]] = {"harris": _harris_home, "brazos": _brazos_home}
#: Each county's public search, and the field that holds a home's key.
SEARCHES: dict[str, tuple[Callable[..., list[dict]], str]] = {
    "harris": (find_similar_harris, "account_number"),
    "brazos": (partial(find_similar_brazos, tax_year=BRAZOS_TAX_YEAR), "prop_id"),
}


@mock.patch(f"{MATH}.NEARBY_PROPERTIES_CAP", CAP)
class StagedSearchTests(TestCase):
    """The first, smaller search never changes a result, and costs at most one query."""

    def _build(self, county: str, place: str) -> str:
        """Leave only this place's homes in the county, and return the subject's key."""
        PropertyRecord.objects.all().delete()
        PropertyAccount.objects.all().delete()
        prefix = f"N{list(PLACES).index(place)}"
        HOMES[county](f"{prefix}0000000000", 0)
        for index, miles in enumerate(PLACES[place], start=1):
            HOMES[county](f"{prefix}{index:010d}", miles, bedrooms=index % 4 + 1)
        return f"{prefix}0000000000"

    def _search(self, county: str, subject: str, radius: float) -> tuple[list[tuple], int, int]:
        """Every result of a search, its distance searches, and all of its queries."""
        find, key_field = SEARCHES[county]
        with CaptureQueriesContext(connection) as queries:
            results = find(subject, max_distance_miles=radius, max_results=50, min_score=0.0)
        rows = [
            (
                getattr(result["property"], key_field),
                result["property"].distance,
                result["similarity_score"],
                result["score_breakdown"],
            )
            for result in results
        ]
        return rows, sum("ACOS(" in query["sql"] for query in queries), len(queries)

    def _assert_both_paths_agree(
        self, county: str, subject: str, radius: float, *, found: int, searches: int
    ) -> None:
        """The staged search gives the ``found`` nearest homes, as one full search does."""
        staged, staged_searches, staged_queries = self._search(county, subject, radius)
        with mock.patch(f"{MATH}.NEARBY_FIRST_SEARCH_MILES", radius):
            full, full_searches, full_queries = self._search(county, subject, radius)

        self.assertEqual(staged, full)
        self.assertEqual(
            sorted(row[0] for row in staged),
            [f"{subject[:2]}{index:010d}" for index in range(1, found + 1)],
        )
        self.assertEqual((staged_searches, full_searches), (searches, 1))
        self.assertEqual(staged_queries - full_queries, searches - 1)

    def test_the_first_search_is_enough_only_when_it_fills_the_cap(self):
        expected = {
            "dense": {"found": 4, "searches": 1},
            "fills the cap exactly": {"found": 4, "searches": 1},
            "one short of the cap": {"found": 4, "searches": 2},
            "rural": {"found": 3, "searches": 2},
        }
        for county in SEARCHES:
            for place, outcome in expected.items():
                with self.subTest(county=county, place=place):
                    subject = self._build(county, place)
                    self._assert_both_paths_agree(county, subject, RADIUS, **outcome)

    def test_a_radius_within_the_first_search_is_searched_once(self):
        for county in SEARCHES:
            subject = self._build(county, "one short of the cap")
            for radius, found in ((0.7, 2), (2.0, 3)):
                with self.subTest(county=county, radius=radius):
                    self._assert_both_paths_agree(county, subject, radius, found=found, searches=1)

    def test_a_radius_just_past_the_first_search_keeps_its_own_edge(self):
        for county in SEARCHES:
            subject = self._build(county, "one short of the cap")
            for radius, found in ((2.05, 3), (2.2, 4)):
                with self.subTest(county=county, radius=radius):
                    self._assert_both_paths_agree(county, subject, radius, found=found, searches=2)


class TiesAtTheCapTests(TestCase):
    """Homes at one distance (a condominium shares one point) are taken in ``pk`` order."""

    def test_the_first_and_the_full_search_keep_the_same_homes(self):
        candidates: dict[str, tuple[QuerySet, Decimal, Decimal]] = {
            "harris": (PropertyRecord.objects.all(), HARRIS_LAT, HARRIS_LON),
            "brazos": (PropertyAccount.objects.all(), BRAZOS_LAT, BRAZOS_LON),
        }
        for county, (queryset, latitude, longitude) in candidates.items():
            home = HOMES[county]
            for index in range(CAP + 3):
                home(f"NC{index:010d}", 1.0)
            pks = list(queryset.order_by("pk").values_list("pk", flat=True))
            # Rewrite the lowest keys, so that the table no longer holds the rows in key order.
            for pk in pks[:3]:
                queryset.filter(pk=pk).update(owner_name="moved")

            for first_miles in (2.0, RADIUS):
                with (
                    self.subTest(county=county, first_miles=first_miles),
                    mock.patch(f"{MATH}.NEARBY_PROPERTIES_CAP", CAP),
                    mock.patch(f"{MATH}.NEARBY_FIRST_SEARCH_MILES", first_miles),
                ):
                    found = nearby_properties(
                        queryset,
                        latitude=float(latitude),
                        longitude=float(longitude),
                        max_distance_miles=RADIUS,
                    )
                    self.assertEqual([row.pk for row in found], pks[:CAP])
