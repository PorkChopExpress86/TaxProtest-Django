"""The report's links and sentences give the minimum score that the page used (#620)."""

from __future__ import annotations

import csv
import re
from decimal import Decimal
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse

from counties.common.contracts import Comp
from counties.common.tests.test_shared_route_characterization import (
    COMPARABLES,
    COUNTIES,
    REPORT,
    County,
    pdf_lines,
)

SCORES = (95.0, 90.0, 85.0, 81.4, 81.3, 81.0)


def find_comps(key: str, *, min_score: float, **limits: float) -> list[Comp]:
    """One made-up home for each of the scores, as the real search filters them."""
    return [
        Comp(
            key=f"COMP{number}",
            address=f"{number} Example Way",
            similarity_score=score,
            match_label="Similar",
            distance=0.5,
            living_area=2000.0,
            assessed_value=Decimal("250000"),
        )
        for number, score in enumerate(SCORES, 1)
        if score >= min_score
    ]


class ExactScoreLinkTests(TestCase):
    def setUp(self):
        for county in COUNTIES:
            county.make_subject()

    def each_county(self):
        for county in COUNTIES:
            with (
                self.subTest(county=county.slug),
                patch.object(county.adapter, "find_comps", side_effect=find_comps),
            ):
                yield county

    def page(self, county: County, route: str, min_score: str | None) -> BeautifulSoup:
        url = reverse(county.adapter.profile.url_name(route), args=[county.key])
        response = self.client.get(url, {} if min_score is None else {"min_score": min_score})
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.content, "html.parser")

    def links(self, page: BeautifulSoup) -> list[str]:
        """The addresses behind "Download CSV" and "Download PDF"."""
        found = [
            str(link["href"])
            for label in ("Download CSV", "Download PDF")
            for link in page.find_all("a")
            if label in link.get_text()
        ]
        self.assertEqual(len(found), 2)
        return found

    def test_the_download_has_the_homes_of_the_page(self):
        for county in self.each_county():
            page = self.page(county, REPORT, "81.4")
            shown = set(re.findall(r"\d Example Way", page.get_text()))
            self.assertEqual(shown, {f"{number} Example Way" for number in (1, 2, 3, 4)})
            rows = self.client.get(self.links(page)[0]).content.decode()
            listed = {cell for row in csv.reader(rows.splitlines()) for cell in row}
            self.assertEqual({cell for cell in listed if "Example Way" in cell}, shown)

    def test_the_links_carry_the_score_of_the_page(self):
        cases = [
            ("81.4", "81.4"),
            ("99.5", "99.5"),
            ("52.123456789", "52.123456789"),
            ("70", "70"),
            (None, "70"),
            ("abc", "70"),
            ("10", "52"),
            ("150", "100"),
        ]
        for county in self.each_county():
            for sent, carried in cases:
                with self.subTest(sent=sent):
                    links = self.links(self.page(county, REPORT, sent))
                    self.assertEqual(
                        [link.split("?")[1] for link in links], [f"min_score={carried}"] * 2
                    )

    def test_the_sentences_name_the_score_of_the_page(self):
        for county in self.each_county():
            for sent, sentence in (
                ("81.4", "similarity score ≥ 81.4"),
                ("70", "similarity score ≥ 70 "),
                ("99.5", "No comparable properties found at similarity score ≥ 99.5."),
            ):
                with self.subTest(sent=sent):
                    text = " ".join(self.page(county, REPORT, sent).get_text(" ").split())
                    self.assertIn(sentence, text)
            shortfall = "no comparables meet the minimum score of 99.5."
            page = self.page(county, REPORT, "99.5")
            self.assertIn(shortfall, " ".join(page.get_text(" ").split()))
            export, pdf = (self.client.get(link) for link in self.links(page))
            self.assertIn(shortfall, export.content.decode())
            self.assertIn(shortfall, " ".join(pdf_lines(pdf)))

    def test_the_wider_search_keeps_the_score(self):
        for county in self.each_county():
            for sent, carried in (("37.55", "37.55"), ("30", "30")):
                with (
                    self.subTest(sent=sent),
                    patch.object(county.adapter, "find_comps", return_value=[]),
                ):
                    page = self.page(county, COMPARABLES, sent)
                    (link,) = [a["href"] for a in page.find_all("a") if "25 miles" in a.get_text()]
                    self.assertTrue(link.endswith(f"&min_score={carried}"), link)
