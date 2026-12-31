"""The report advises to lower the minimum score only when its slider can go lower (#674)."""

from __future__ import annotations

import csv
from collections.abc import Iterator
from dataclasses import replace

from bs4 import BeautifulSoup
from django.test import TestCase

from counties.common.contracts import Comp
from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    COUNTIES,
    CSV,
    PDF,
    REPORT,
    County,
    get,
    pdf_lines,
)

ALREADY_LOWEST = "The minimum score is already at its lowest setting; this is thin evidence."
LOWER = "Lower the minimum score to find at least 3 comparables."
TRY_BELOW = "Try lowering the minimum score using the slider below."
TRY_ABOVE = "Try lowering the minimum score using the slider above."

#: Scores whose slider stands at its lowest position, and scores whose slider stands above it.
AT_THE_LOWEST = ("52", "52.3", "52.49")
ABOVE_THE_LOWEST = ("52.5", "52.6", "53", "70")


class LowestScoreAdviceTests(TestCase):
    def setUp(self):
        for county in COUNTIES:
            county.make_subject()

    def each_county(self) -> Iterator[County]:
        for county in COUNTIES:
            with self.subTest(county=county.slug):
                yield county

    def page(self, county: County, score: str, comps: list[Comp]) -> tuple[BeautifulSoup, str]:
        """The report page and its text on one line."""
        response = get(self.client, county, REPORT, county.key, comps, min_score=score)
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        return page, " ".join(page.get_text(" ").split())

    def test_the_advice_to_lower_agrees_with_the_slider(self):
        for county in self.each_county():
            for score in AT_THE_LOWEST + ABOVE_THE_LOWEST:
                with self.subTest(score=score):
                    page, text = self.page(county, score, [])
                    [slider] = page.select("#min_score_slider")
                    can_go_lower = int(str(slider["value"])) > int(str(slider["min"]))
                    self.assertEqual(can_go_lower, score in ABOVE_THE_LOWEST)
                    for advice in (LOWER, TRY_BELOW, TRY_ABOVE):
                        self.assertEqual(advice in text, can_go_lower, advice)
                    self.assertEqual(ALREADY_LOWEST in text, not can_go_lower)
                    self.assertIn("No qualifying comparables found", text)
                    self.assertIn(
                        f"No comparable properties found at similarity score ≥ {score}.", text
                    )

    def test_every_surface_says_that_the_score_is_at_its_lowest(self):
        headlines = (
            "no comparables meet the minimum score of 52.3.",
            "only 1 comparable meets the minimum score of 52.3.",
            "only 2 comparables meet the minimum score of 52.3.",
        )
        for county in self.each_county():
            for count, headline in enumerate(headlines):
                with self.subTest(comps=count):
                    comps = comparables_at(*[125] * count)
                    _, page = self.page(county, "52.3", comps)
                    export, pdf = (
                        get(self.client, county, route, county.key, comps, min_score="52.3")
                        for route in (CSV, PDF)
                    )
                    rows = list(csv.DictReader(export.content.decode().splitlines()))
                    [notice] = {row["comparable_shortfall"] for row in rows}
                    for text in (page, notice, " ".join(pdf_lines(pdf))):
                        self.assertIn(f"{headline} {ALREADY_LOWEST}", text)
                        self.assertNotIn("Lower the minimum score", text)

    def test_comparables_without_a_value_get_the_same_advice(self):
        """Three of them are no shortfall, so only the box above the table can give advice."""
        comps = [replace(comp, assessed_value=None) for comp in comparables_at(125, 125, 125)]
        for county in self.each_county():
            for score, advised in (("52", False), ("70", True)):
                with self.subTest(score=score):
                    _, text = self.page(county, score, comps)
                    self.assertIn("No qualifying comparables found", text)
                    self.assertNotIn("Comparable shortfall", text)
                    self.assertEqual(TRY_BELOW in text, advised)
                    self.assertNotIn(TRY_ABOVE, text)
