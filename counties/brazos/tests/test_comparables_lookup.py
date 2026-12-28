"""Homes that cannot be compared take no place among the comparables (issue #580)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazos.adapter import adapter
from counties.brazos.models import BrazosPropertySnapshot, SnapshotOutcome
from counties.common.tests.similarity_scenarios import BRAZOS_TAX_YEAR, brazos_property

SUBJECT = "BS0000000001"
GOOD_HOMES = ["BGOOD1", "BGOOD2", "BGOOD3", "BGOOD4"]


def seed_home(prop_id: str, **fields: Any) -> None:
    """One home at the subject's place and like it in every scored fact, unless overridden."""
    fields.setdefault("acreage", ("0.25",))
    brazos_property(
        prop_id,
        improvements=({"year_built": 2006, "building": {}, "second_floor": True},),
        **fields,
    )


def seed_ineligible(count: int, *, acreage: tuple[str, ...]) -> None:
    """Homes nearer than the good ones, and alike in all but the missing living area.

    With land they are in the land comparison mode, without it they cannot be compared at all.
    """
    for number in range(count):
        seed_home(f"BNOAREA{number:02d}", living_area=None, acreage=acreage)


class HomesThatCannotBeComparedTests(TestCase):
    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=BRAZOS_TAX_YEAR,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=BRAZOS_TAX_YEAR,
            gis_source_year=BRAZOS_TAX_YEAR,
        )
        seed_home(SUBJECT)

    def seed_good_homes(self) -> None:
        """Each is less like the subject than the one before it, and all score above 70."""
        for number, key in enumerate(GOOD_HOMES, start=1):
            seed_home(key, lat_offset="0.01", living_area=Decimal(2200 + 400 * number))

    def found(self, max_results: int) -> list[str]:
        comps = adapter.find_comps(
            SUBJECT, max_distance_miles=10.0, max_results=max_results, min_score=30.0
        )
        return [comp.key for comp in comps]

    def test_the_page_and_the_report_show_the_homes_behind_them(self):
        self.seed_good_homes()
        seed_ineligible(50, acreage=())

        for name in ("brazos_similar_properties", "brazos_protest_analysis"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, args=[SUBJECT]))

                self.assertEqual(response.status_code, 200)
                self.assertEqual({comp.key for comp in response.context["comps"]}, set(GOOD_HOMES))
                self.assertNotContains(response, "Comparable shortfall")
                self.assertNotContains(response, "closest matches")

    def test_the_best_homes_fill_the_result_limit(self):
        self.seed_good_homes()
        seed_ineligible(3, acreage=())

        self.assertEqual(self.found(max_results=2), GOOD_HOMES[:2])
        self.assertEqual(self.found(max_results=50), GOOD_HOMES)

    def test_homes_of_the_other_comparison_mode_take_no_place_either(self):
        self.seed_good_homes()
        seed_ineligible(3, acreage=("0.25",))

        self.assertEqual(self.found(max_results=2), GOOD_HOMES[:2])
        self.assertEqual(self.found(max_results=50), GOOD_HOMES)

    def assert_same_queries_for_1_and_30(self, *, comparable: bool) -> None:
        """The homes have no value: three with one make the subject's report ready, which costs
        two more queries that have nothing to do with the search."""
        counts = []
        for start, end in ((0, 1), (1, 30)):
            for number in range(start, end):
                seed_home(
                    f"BHOME{number:02d}",
                    living_area=Decimal("2200") if comparable else None,
                    acreage=(),
                    assessed_value=None,
                )
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(reverse("brazos_similar_properties", args=[SUBJECT]))
            self.assertEqual(bool(page.context["comps"]), comparable)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_the_queries_of_the_page_do_not_grow_with_the_candidates(self):
        self.assert_same_queries_for_1_and_30(comparable=True)

    def test_the_queries_do_not_grow_when_no_candidate_can_be_compared(self):
        self.assert_same_queries_for_1_and_30(comparable=False)
