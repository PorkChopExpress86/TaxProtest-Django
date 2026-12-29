"""A home without good matches still gets comparables, on the comparables page only (issue #558).

When the search finds no comparable, the page shows the closest matches with their real scores,
says so, and gives no recommendation and no percentile, whatever they score. Harris first looks
inside its living-area window, and outside it only when the window holds no home at all. The report,
its CSV and its PDF show none of them.

Weak comparables that reach a low minimum score are ordinary ones: they support a recommendation,
and the page warns that it is weak evidence (issue #578).
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from html import unescape
from typing import Any

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import strip_tags

from counties.brazoria.models import PropertyAccount as BrazoriaPropertyAccount
from counties.brazoria.tests.test_pages import SUBJECT as BRAZORIA_SUBJECT
from counties.brazoria.tests.test_pages import seed_report_ready as seed_brazoria
from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount, SnapshotOutcome
from counties.common.tests.similarity_scenarios import (
    BRAZOS_TAX_YEAR,
    brazos_property,
    harris_property,
)
from counties.common.tests.test_shared_route_characterization import pdf_lines

NOTICE = (
    "No comparable meets both the search limits and the minimum score of {}. "
    "The closest matches are shown instead."
)
WEAK_EVIDENCE = (
    "Weak evidence: these homes are poor matches (average match score {}). "
    "A higher minimum score leaves poor matches out, but may leave too few homes for a "
    "recommendation.{}"
)
LARGER_RADIUS = " A larger radius may find better ones."
BAND_LABELS = ("Best match", "Highly similar", "Good match", "OK match", "Broad match")
SHORTFALL = (
    "Comparable shortfall: no comparables meet the minimum score of 70. "
    "Lower the minimum score to find at least 3 comparables."
)
HARRIS_SUBJECT = "HS0000000001"
BRAZOS_SUBJECT = "BS0000000001"

#: A mansion, unlike ``PLAIN`` in every fact that is scored.
GRAND: dict[str, Any] = {
    "quality_code": "X",
    "condition_code": "Excellent",
    "year_built": 2024,
    "effective_year": 2024,
    "bedrooms": 12,
    "bathrooms": Decimal("11"),
    "stories": Decimal("4"),
    "building_type": "GRAND",
    "building_style": "GRAND",
    "building_class": "GRAND",
}
PLAIN: dict[str, Any] = {
    "quality_code": "D",
    "condition_code": "Fair",
    "year_built": 1960,
    "effective_year": 1960,
    "bedrooms": 2,
    "bathrooms": Decimal("1"),
    "stories": Decimal("1"),
}


def harris_home(key: str, area: int, *, miles: float = 0.0, **facts: Any) -> None:
    harris_property(
        key,
        lat_offset=f"{miles / 69:.7f}",
        land_area=Decimal(facts.pop("land_area", 9000)),
        building={"heat_area": Decimal(area), **facts},
    )


def harris_mansion(area: int = 20000) -> None:
    harris_home(HARRIS_SUBJECT, area, land_area=200000, **GRAND)


def brazos_home(key: str, *, miles: float = 0.0, **fields: Any) -> None:
    """A Brazos home unlike the subject in every fact that is scored."""
    brazos_property(
        key,
        lat_offset=f"{miles / 69:.7f}",
        living_area=Decimal(fields.pop("living_area", 9000)),
        class_code="RV9",
        year_built=1950,
        improvements=(
            {
                "year_built": 1950,
                "building": {"bedrooms": 1, "bathrooms": Decimal("9"), "exterior_wall": "ZZ"},
            },
        ),
        acreage=fields.pop("acreage", ("9.00",)),
        **fields,
    )


def brazos_subject() -> None:
    BrazosPropertySnapshot.objects.create(
        tax_year=BRAZOS_TAX_YEAR,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=BRAZOS_TAX_YEAR,
        gis_source_year=BRAZOS_TAX_YEAR,
    )
    brazos_property(
        BRAZOS_SUBJECT,
        improvements=({"year_built": 2006, "building": {}, "second_floor": True},),
        acreage=("0.25",),
    )


class ClosestComparablesTests(TestCase):
    def get(self, name: str, key: str, **params: Any):
        response = self.client.get(reverse(name, args=[key]), params)
        self.assertEqual(response.status_code, 200)
        return response

    def follow_wider_search(self, page):
        wider = "?max_distance=25&max_results=100&min_score=30"
        self.assertContains(page, f'<a href="{wider}"')
        self.assertIn("Search within 25 miles, up to 100 results", self.text(page))
        return self.client.get(page.request["PATH_INFO"] + wider)

    def text(self, response) -> str:
        return " ".join(unescape(strip_tags(response.content.decode())).split())

    def advice(self, page) -> str:
        """What the page advises after it says that it cannot give a recommendation."""
        _, after = self.text(page).split("Not enough similar properties with pricing data ")
        return after.split(" Search Settings")[0].removeprefix("to make a recommendation.").strip()

    def assert_closest(self, response, keys: list[str], *, min_score: int = 30) -> None:
        """The page shows ``keys`` as the closest matches, and draws no conclusion from them."""
        comps = response.context["comps"]
        self.assertEqual([comp.key for comp in comps], keys)
        text = self.text(response)
        self.assertIn(NOTICE.format(min_score), text)
        self.assertIn("Closest Matches", text)
        self.assertNotIn("Similar Properties Found", text)
        for comp in comps:
            self.assertGreater(comp.similarity_score, 0)
            self.assertIn(f"{comp.similarity_score:.1f} Closest match Score Details", text)
        for label in BAND_LABELS:
            self.assertNotIn(label, text)
        self.assertIsNone(response.context["recommendation"])
        self.assertNotIn("Weak evidence", text)
        self.assertNotIn("Comp Median", text)
        self.assertIn("Price per Sqft: $", text)
        self.assertIsNone(response.context["subject_percentile"])
        self.assertNotIn("percentile", text)

    def assert_ordinary(self, response, keys: list[str]) -> None:
        """The page shows ``keys`` as comparables that reach the minimum score."""
        self.assertEqual([comp.key for comp in response.context["comps"]], keys)
        text = self.text(response)
        self.assertNotIn("closest matches", text)
        self.assertIn("Similar Properties Found", text)

    def assert_report_has_no_comparables(self, prefix: str, key: str) -> None:
        report = self.get(f"{prefix}protest_analysis", key)
        self.assertEqual(report.context["comps"], [])
        self.assertIsNone(report.context["equity"].estimated_savings)
        text = self.text(report)
        self.assertIn(SHORTFALL, text)
        self.assertNotIn("Estimated value reduction", text)
        self.assertNotIn("closest matches", text)

        export = self.get(f"{prefix}protest_analysis_export", key)
        [row] = csv.DictReader(io.StringIO(export.content.decode()))
        self.assertEqual(
            {name: cell for name, cell in row.items() if cell}, {"comparable_shortfall": SHORTFALL}
        )

        pdf = " ".join(pdf_lines(self.get(f"{prefix}protest_analysis_pdf", key)))
        self.assertIn(SHORTFALL, pdf)
        self.assertNotIn("closest matches", pdf)

    # -- outside the Harris window -----------------------------------------

    def test_a_home_with_no_home_of_its_size_gets_the_three_closest(self):
        harris_mansion()
        for number, miles in enumerate((3.0, 0.5, 6.0, 1.5), start=1):
            harris_home(f"HP000000000{number}", 2000, miles=miles, **PLAIN)

        page = self.get("similar_properties", HARRIS_SUBJECT)

        self.assert_closest(page, ["HP0000000002", "HP0000000004", "HP0000000001"])
        self.assert_report_has_no_comparables("", HARRIS_SUBJECT)

    def test_homes_of_another_size_are_only_closest_matches_even_above_the_minimum(self):
        """Alike in all but size, they score above 70, and still support no conclusion."""
        harris_home(HARRIS_SUBJECT, 2000)
        keys = [f"HP000000000{number}" for number in range(1, 5)]
        for number, key in enumerate(keys, start=1):
            harris_home(key, 9000, miles=number / 2)

        page = self.get("similar_properties", HARRIS_SUBJECT)

        self.assert_closest(page, keys[:3])
        self.assertGreaterEqual(page.context["comps"][-1].similarity_score, 70)
        self.assert_report_has_no_comparables("", HARRIS_SUBJECT)

    def test_a_high_score_is_still_labelled_a_closest_match_in_every_county(self):
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HNEAR", 2600, miles=1)
        brazos_subject()
        brazos_property("BNEAR", lat_offset="0.01", acreage=("0.25",))
        seed_brazoria()
        brazoria_comps = BrazoriaPropertyAccount.objects.exclude(prop_id=BRAZORIA_SUBJECT)
        brazoria_comps.update(living_area=Decimal(2600))

        for name, key, closest in (
            ("similar_properties", HARRIS_SUBJECT, ["HNEAR"]),
            ("brazos_similar_properties", BRAZOS_SUBJECT, ["BNEAR"]),
            (
                "brazoria_similar_properties",
                BRAZORIA_SUBJECT,
                ["000000020001", "000000020002", "000000020003"],
            ),
        ):
            with self.subTest(name=name):
                page = self.get(name, key, min_score=99)

                self.assert_closest(page, closest, min_score=99)
                self.assertGreaterEqual(page.context["comps"][-1].similarity_score, 70)

    def test_closest_matches_of_another_size_advise_a_larger_radius_only(self):
        """A lower minimum score brings no home of another size inside the search limits."""
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HLARGE", 9000, miles=1)

        for radius, advice in ((10, "Try expanding your search radius."), (25, "")):
            with self.subTest(radius=radius):
                page = self.get("similar_properties", HARRIS_SUBJECT, max_distance=radius)

                self.assert_closest(page, ["HLARGE"])
                self.assertEqual(self.advice(page), advice)

    def test_closest_matches_advise_a_lower_score_when_it_gives_a_recommendation(self):
        harris_home(HARRIS_SUBJECT, 2000)
        brazos_subject()
        for number in range(1, 4):
            harris_home(f"HP000000000{number}", 2900, miles=number, land_area=90000)
            brazos_property(f"BP000000000{number}", lat_offset="0.01", acreage=("0.25",))
        both = "Try expanding your search radius or lowering the minimum similarity score."

        for name, key in (
            ("similar_properties", HARRIS_SUBJECT),
            ("brazos_similar_properties", BRAZOS_SUBJECT),
        ):
            for radius, advice in ((10, both), (25, "Try lowering the minimum similarity score.")):
                with self.subTest(name=name, radius=radius):
                    page = self.get(name, key, max_distance=radius, min_score=99)

                    self.assertIn(NOTICE.format(99), self.text(page))
                    self.assertEqual(self.advice(page), advice)
                    lower = self.get(name, key, max_distance=radius, min_score=10)
                    self.assertIsNotNone(lower.context["recommendation"])

    def test_closest_matches_advise_no_lower_score_when_two_homes_would_reach_it(self):
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HNEAR1", 2100, miles=1)
        harris_home("HNEAR2", 2100, miles=2)
        harris_home("HFAR", 2100, miles=30)

        page = self.get("similar_properties", HARRIS_SUBJECT, max_distance=25, min_score=99)
        self.assertIn(NOTICE.format(99), self.text(page))
        self.assertEqual(self.advice(page), "")

    def test_closest_matches_advise_no_lower_score_when_the_result_limit_leaves_too_few(self):
        harris_home(HARRIS_SUBJECT, 2000)
        for number in range(1, 4):
            harris_home(f"HNEAR{number}", 2100, miles=number)

        for limit, advice in ((2, ""), (3, "Try lowering the minimum similarity score.")):
            with self.subTest(limit=limit):
                page = self.get(
                    "similar_properties",
                    HARRIS_SUBJECT,
                    max_distance=25,
                    min_score=99,
                    max_results=limit,
                )

                self.assertIn(NOTICE.format(99), self.text(page))
                self.assertEqual(self.advice(page), advice)

    def test_closest_matches_advise_no_lower_score_than_the_form_offers(self):
        harris_mansion()
        for number in range(1, 4):
            harris_home(f"HP000000000{number}", 10500, miles=number, **PLAIN)
        page = self.get("similar_properties", HARRIS_SUBJECT, max_distance=25)
        self.assert_closest(page, ["HP0000000001", "HP0000000002", "HP0000000003"])
        self.assertEqual(self.advice(page), "")

    def test_too_few_comparables_advise_only_what_the_form_still_offers(self):
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HGOOD", 2000, miles=1)

        for radius, min_score, advice in (
            (
                20,
                20,
                "Try expanding your search radius or lowering the minimum similarity score.",
            ),
            (25, 30, "Try lowering the minimum similarity score."),
            (10, 10, "Try expanding your search radius."),
            (25, 10, ""),
        ):
            with self.subTest(radius=radius, min_score=min_score):
                page = self.get(
                    "similar_properties", HARRIS_SUBJECT, max_distance=radius, min_score=min_score
                )

                self.assert_ordinary(page, ["HGOOD"])
                self.assertEqual(self.advice(page), advice)

    def test_one_match_inside_the_window_keeps_the_window(self):
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HINSIDE", 2100, miles=1)
        harris_home("HOUTSIDE", 3100, miles=0.5)

        page = self.get("similar_properties", HARRIS_SUBJECT)
        self.assert_ordinary(page, ["HINSIDE"])
        self.assertIn(
            "Try expanding your search radius or lowering the minimum similarity score.",
            self.text(page),
        )

    def test_weak_matches_inside_the_window_keep_the_window(self):
        harris_mansion()
        for number, miles in enumerate((3.0, 0.5, 6.0, 1.5), start=1):
            harris_home(f"HP000000000{number}", 10500, miles=miles, **PLAIN)
        # Alike in all but size, so it would be the best match without the window.
        harris_home("HOUTSIDE", 9000, land_area=200000, **GRAND)

        page = self.get("similar_properties", HARRIS_SUBJECT)

        self.assert_closest(page, ["HP0000000002", "HP0000000004", "HP0000000001"])
        self.assertLess(page.context["comps"][0].similarity_score, 30)

    def test_the_second_search_needs_a_building_and_an_area(self):
        harris_mansion()
        harris_home("HPLAIN", 2000, miles=2, **PLAIN)
        harris_property("HNOBUILDING", land_area=Decimal(200000))
        harris_property("HNOAREA", land_area=Decimal(200000), building={"heat_area": None})

        page = self.get("similar_properties", HARRIS_SUBJECT)

        self.assert_closest(page, ["HPLAIN"])

    def test_nothing_within_the_radius_still_finds_nothing(self):
        harris_mansion()
        harris_home("HFAR", 2000, miles=12, **PLAIN)
        brazos_subject()
        brazos_home("BFAR", miles=12)

        for name, key in (
            ("similar_properties", HARRIS_SUBJECT),
            ("brazos_similar_properties", BRAZOS_SUBJECT),
        ):
            with self.subTest(key=key):
                page = self.get(name, key)

                self.assertEqual(page.context["comps"], [])
                self.assertIn("No Similar Properties Found", self.text(page))
                self.assertNotIn("closest matches", self.text(page))
                self.assertIn(
                    "This search found no comparable home within 10 miles.", self.text(page)
                )
                self.assertNotIn("lowering the minimum similarity score", self.text(page))
                self.assertTrue(self.follow_wider_search(page).context["comps"])

    def test_the_wider_search_reaches_homes_that_the_result_limit_hid(self):
        brazos_subject()
        for number in range(20):  # Alike, but not comparable without a living area.
            brazos_property(f"BNOAREA{number:02d}", lat_offset="0.01", living_area=None)
        brazos_home("BELIGIBLE", miles=5)

        page = self.get("brazos_similar_properties", BRAZOS_SUBJECT)

        self.assertEqual(page.context["comps"], [])
        wider = self.follow_wider_search(page)
        self.assertEqual([comp.key for comp in wider.context["comps"]], ["BELIGIBLE"])

    def test_the_widest_radius_offers_no_wider_one(self):
        harris_mansion()

        page = self.get("similar_properties", HARRIS_SUBJECT, max_distance=25)

        self.assertIn("This search found no comparable home within 25 miles.", self.text(page))
        self.assertNotIn("expanding your search radius", self.text(page))
        self.assertNotContains(page, "Search within 25 miles")

    def test_the_queries_do_not_grow_with_the_candidates(self):
        harris_mansion()
        counts = []
        for batch, size in enumerate((1, 30)):
            for number in range(size):
                harris_home(f"HP{batch}{number:09d}", 2000, miles=1, **PLAIN)
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue(self.get("similar_properties", HARRIS_SUBJECT).context["comps"])
            counts.append(len(queries))

        self.assertEqual(counts[0], counts[1])

    # -- below the minimum score, in both counties ---------------------------

    def test_a_brazos_home_whose_matches_are_all_weak_gets_the_three_closest(self):
        brazos_subject()
        for number, miles in enumerate((3.0, 0.5, 6.0, 1.5), start=1):
            brazos_home(f"BP000000000{number}", miles=miles)

        page = self.get("brazos_similar_properties", BRAZOS_SUBJECT)

        self.assert_closest(page, ["BP0000000002", "BP0000000004", "BP0000000001"])
        self.assert_report_has_no_comparables("brazos_", BRAZOS_SUBJECT)

    def test_no_more_are_shown_than_the_page_asks_for(self):
        harris_mansion()
        brazos_subject()
        for number in range(1, 5):
            harris_home(f"HP000000000{number}", 2000, miles=number, **PLAIN)
            brazos_home(f"BP000000000{number}", miles=number)

        page = self.get("similar_properties", HARRIS_SUBJECT, max_results=2)
        self.assert_closest(page, ["HP0000000001", "HP0000000002"])
        page = self.get("brazos_similar_properties", BRAZOS_SUBJECT, max_results=2)
        self.assert_closest(page, ["BP0000000001", "BP0000000002"])

    def test_one_match_that_reaches_the_minimum_adds_no_weaker_one(self):
        harris_home(HARRIS_SUBJECT, 2000)
        harris_home("HGOOD", 2000, miles=1)
        harris_home("HWEAK", 2900, miles=0.5, land_area=90000, **PLAIN)
        brazos_subject()
        brazos_property(
            "BGOOD",
            lat_offset="0.01",
            improvements=({"year_built": 2006, "building": {}, "second_floor": True},),
            acreage=("0.25",),
        )
        brazos_home("BWEAK", miles=0.5)

        for name, key, good in (
            ("similar_properties", HARRIS_SUBJECT, "HGOOD"),
            ("brazos_similar_properties", BRAZOS_SUBJECT, "BGOOD"),
        ):
            with self.subTest(key=key):
                self.assert_ordinary(self.get(name, key, min_score=60), [good])

    def test_matches_that_reach_the_minimum_keep_their_recommendation(self):
        harris_home(HARRIS_SUBJECT, 2000)
        for number in range(1, 4):
            harris_home(f"HP000000000{number}", 2000, miles=number)

        page = self.get("similar_properties", HARRIS_SUBJECT)

        self.assertEqual(page.context["recommendation"].level, "neutral")
        self.assertEqual(page.context["subject_percentile"], 100.0)
        for name in ("similar_properties", "protest_analysis", "protest_analysis_export"):
            with self.subTest(name=name):
                text = self.text(self.get(name, HARRIS_SUBJECT))
                self.assertIn("Best match", text)
                self.assertNotIn("closest match", text.lower())
                self.assertNotIn("Weak evidence", text)
        # The PDF prints scores without a label.
        pdf = " ".join(pdf_lines(self.get("protest_analysis_pdf", HARRIS_SUBJECT)))
        self.assertIn("002 Golden St: score 98.5", pdf)
        self.assertNotIn("closest match", pdf.lower())
        self.assertNotIn("Weak evidence", pdf)

    # -- weak comparables behind a recommendation ----------------------------

    def test_a_brazos_recommendation_from_weak_matches_has_a_warning_at_every_verdict(self):
        brazos_subject()
        for number in range(1, 5):  # At $71.43 per sqft; the subject has 2,200 sqft.
            brazos_home(f"BWEAK{number}", miles=number / 4, living_area=4200, acreage=("0.25",))

        for assessed, verdict in (
            (300000, "Recommend protesting"),
            (180000, "Consider protesting"),
            (157000, "Borderline – depends on other factors"),
            (110000, "Protest not recommended"),
        ):
            with self.subTest(verdict=verdict):
                PropertyAccount.objects.filter(prop_id=BRAZOS_SUBJECT).update(
                    assessed_value=assessed
                )
                page = self.get("brazos_similar_properties", BRAZOS_SUBJECT, min_score=10)

                self.assert_ordinary(page, ["BWEAK1", "BWEAK2", "BWEAK3", "BWEAK4"])
                warning = WEAK_EVIDENCE.format("16.6", LARGER_RADIUS)
                self.assertIn(f"{verdict} {warning} Your price per sqft", self.text(page))
                self.assertIn("percentile", self.text(page))

    def test_a_harris_recommendation_from_weak_matches_has_a_warning(self):
        harris_mansion()
        for number in range(1, 5):
            harris_home(f"HP000000000{number}", 10500, miles=number, **PLAIN)

        for radius, average, larger in ((10, "6.8", LARGER_RADIUS), (25, "7.4", "")):
            with self.subTest(radius=radius):
                page = self.get(
                    "similar_properties", HARRIS_SUBJECT, min_score=0, max_distance=radius
                )

                text = self.text(page)
                warning = WEAK_EVIDENCE.format(average, larger)
                self.assertIn(f"Protest not recommended {warning} Your price per sqft", text)
