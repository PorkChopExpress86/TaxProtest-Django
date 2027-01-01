"""The invariant this package exists to hold: every county gets the same pages.

Counties differ in their ETL and their models; the search / compare / analyse
surface must not. These tests assert that structurally rather than per-county,
so adding a third county cannot quietly ship a narrower site.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from inspect import unwrap
from unittest.mock import patch

import time_machine
from bs4 import BeautifulSoup, Tag
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, resolve, reverse

from counties.brazoria.adapter import adapter as brazoria_adapter
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
)
from counties.brazoria.models import (
    PropertyAccount as BrazoriaPropertyAccount,
)
from counties.brazoria.models import (
    PropertyExtraFeature as BrazoriaPropertyExtraFeature,
)
from counties.brazoria.tests.test_pages import seed_report_ready as brazoria_report_ready_subject
from counties.brazos.adapter import adapter as brazos_adapter
from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyExtraFeature,
    PropertyLand,
    SnapshotOutcome,
)
from counties.common.analysis import recommend_protest, summarize_equity
from counties.common.contracts import Comp, Subject
from counties.common.tax_models import AssessmentHistory
from counties.common.tests.similarity_scenarios import (
    build_brazos_residential_scenario,
    build_harris_residential_scenario,
)
from counties.common.urls import _ROUTES
from counties.harris.adapter import adapter as harris_adapter
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.tests.test_readiness import add_distant_report_pool

ADAPTERS = (harris_adapter, brazos_adapter, brazoria_adapter)


def brazos_report_ready_subject():
    """Brazos subject 000000010013, report-ready with three nearby comparables."""
    BrazosPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
        gis_source_year=2025,
    )
    PropertyAccount.objects.create(
        prop_id="000000010013",
        tax_year=2025,
        owner_name="TARGET OWNER",
        situs_address="100 MAIN ST",
        situs_zip="77801",
        latitude=Decimal("30.6700000"),
        longitude=Decimal("-96.3700000"),
        coordinate_source="bcad-certified-gis",
        coordinate_source_year=2025,
        living_area=Decimal("2000"),
        assessed_value=Decimal("300000"),
        class_code="RV3",
    )
    PropertyLand.objects.create(
        prop_id="000000010013", tax_year=2025, land_seq=1, acreage=Decimal("0.2500")
    )
    for index in range(1, 4):
        prop_id = f"0000000200{index:02d}"
        PropertyAccount.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            owner_name=f"COMP {index}",
            situs_address=f"{100 + index} MAIN ST",
            situs_zip="77801",
            latitude=Decimal("30.6701000") + Decimal(index) / Decimal("100000"),
            longitude=Decimal("-96.3701000"),
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=2025,
            living_area=Decimal("2000"),
            assessed_value=Decimal("250000"),
            class_code="RV3",
        )
        PropertyLand.objects.create(
            prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal("0.2500")
        )


def harris_report_ready_subject():
    """Harris subject SHARED001, report-ready against a distant qualifying pool."""
    add_distant_report_pool()
    prop = PropertyRecord.objects.create(
        address="1 Shared St",
        city="Houston",
        zipcode="77001",
        owner_name="Shared Owner",
        account_number="SHARED001",
        is_residential=True,
        is_data_ready=True,
        street_number="1",
        street_name="Shared St",
        assessed_value=300000,
        building_area=2000,
        latitude=29.8,
        longitude=-95.5,
    )
    BuildingDetail.objects.create(
        property=prop,
        account_number=prop.account_number,
        building_number=1,
        heat_area=2000,
        is_active=True,
    )


# Each county's adapter, its report-ready subject's key, and what creates that subject.
REPORT_READY_SUBJECTS = (
    (harris_adapter, "SHARED001", harris_report_ready_subject),
    (brazos_adapter, "000000010013", brazos_report_ready_subject),
    (brazoria_adapter, "000000010013", brazoria_report_ready_subject),
)


def comparables_at(*values_per_sqft):
    """One 2,000 sqft comparable at each of the given $/sqft values."""
    return [
        Comp(
            key=f"COMP{index}",
            address=f"{index} Comparable Ln",
            similarity_score=88.0,
            match_label="Highly similar",
            assessed_value=Decimal(str(value)) * 2000,
            living_area=2000.0,
        )
        for index, value in enumerate(values_per_sqft)
    ]


class EveryCountyHasTheSamePagesTests(SimpleTestCase):
    def test_all_shared_routes_reverse_for_every_county(self):
        for adapter in ADAPTERS:
            for _view, suffix, name in _ROUTES:
                url_name = adapter.profile.url_name(name)
                args = ["KEY123"] if "<str:key>" in suffix else []
                try:
                    reverse(url_name, args=args)
                except NoReverseMatch:  # pragma: no cover - failure path
                    self.fail(f"{adapter.profile.slug} is missing the {name!r} page ({url_name})")

    def test_every_route_is_served_by_the_shared_view(self):
        for adapter in ADAPTERS:
            for view, suffix, name in _ROUTES:
                args = ["KEY123"] if "<str:key>" in suffix else []
                match = resolve(reverse(adapter.profile.url_name(name), args=args))
                # county_urlpatterns binds the adapter with functools.partial.
                self.assertIs(unwrap(match.func.func), view)
                self.assertIs(match.func.keywords["adapter"], adapter)

    def test_counties_do_not_collide_on_url_names(self):
        names = [
            adapter.profile.url_name(name)
            for adapter in ADAPTERS
            for _view, _suffix, name in _ROUTES
        ]
        self.assertEqual(len(names), len(set(names)))

    def test_each_county_declares_the_columns_its_pages_need(self):
        for adapter in ADAPTERS:
            profile = adapter.profile
            self.assertTrue(profile.search_fields, f"{profile.slug} has no search fields")
            self.assertTrue(profile.search_columns, f"{profile.slug} has no result columns")
            self.assertTrue(profile.comp_columns, f"{profile.slug} has no comparable columns")


class NulCharacterIsRefusedTests(SimpleTestCase):
    """PostgreSQL's driver raises on a NUL, so no shared page may send one to a query.

    ``SimpleTestCase`` refuses every query, the publication lock's included, so each answer here
    also came before the first one.
    """

    def assert_refused(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content.decode(), "The request contains a NUL character (%00).")

    def test_search_page_refuses_a_nul_in_any_search_field(self):
        for adapter in ADAPTERS:
            url = reverse(adapter.profile.url_name("index"))
            for field in adapter.profile.search_fields:
                with self.subTest(url=url, field=field.name):
                    self.assert_refused(self.client.get(url, {field.name: "77001\0"}))

    def test_export_refuses_a_nul_in_any_search_field(self):
        for adapter in ADAPTERS:
            url = reverse(adapter.profile.url_name("export_csv"))
            for field in adapter.profile.search_fields:
                with self.subTest(url=url, field=field.name):
                    self.assert_refused(self.client.get(url, {field.name: "77001\0"}))

    def test_every_page_refuses_a_nul_in_a_setting_that_reaches_no_query(self):
        for adapter in ADAPTERS:
            for _view, suffix, name in _ROUTES:
                args = ["KEY123"] if "<str:key>" in suffix else []
                url = reverse(adapter.profile.url_name(name), args=args)
                with self.subTest(url=url):
                    self.assert_refused(self.client.get(url, {"min_score": "50\0"}))

    def test_posted_search_refuses_a_nul_in_any_search_field(self):
        for adapter in ADAPTERS:
            url = reverse(adapter.profile.url_name("index"))
            for field in adapter.profile.search_fields:
                with self.subTest(url=url, field=field.name):
                    self.assert_refused(self.client.post(url, {field.name: "77001\0"}))

    def test_every_page_with_a_property_key_refuses_a_nul_in_it(self):
        for adapter in ADAPTERS:
            for _view, suffix, name in _ROUTES:
                if "<str:key>" not in suffix:
                    continue
                url = reverse(adapter.profile.url_name(name), args=["KEY123\0"])
                with self.subTest(url=url):
                    self.assert_refused(self.client.get(url))


class SharedEquityMathTests(SimpleTestCase):
    """The analysis is county-neutral, so it is tested on neutral records."""

    def _comp(self, key, assessed, area, score=80.0):
        return Comp(
            key=key,
            address=f"{key} Test St",
            similarity_score=score,
            match_label="Highly similar",
            assessed_value=Decimal(assessed),
            living_area=area,
        )

    def test_equity_gap_and_savings(self):
        subject = Subject(
            key="S1",
            address_line="1 Test St",
            assessed_value=Decimal("370000"),
            living_area=2000.0,
        )
        comps = [self._comp("C1", "320000", 2000.0), self._comp("C2", "340000", 2000.0)]

        equity = summarize_equity(subject, comps)

        self.assertAlmostEqual(equity.subject_value_per_sqft, 185.0)
        self.assertAlmostEqual(equity.median_comp_value_per_sqft, 165.0)
        self.assertAlmostEqual(equity.equity_gap_per_sqft, 20.0)
        self.assertAlmostEqual(equity.estimated_savings, 40000.0)
        self.assertEqual(equity.comps_below_subject, 2)
        self.assertEqual(equity.median_assessed_value, Decimal("330000.00"))

    def test_savings_never_goes_negative(self):
        subject = Subject(
            key="S1",
            address_line="1 Test St",
            assessed_value=Decimal("200000"),
            living_area=2000.0,
        )
        equity = summarize_equity(subject, [self._comp("C1", "400000", 2000.0)])

        self.assertLess(equity.equity_gap_per_sqft, 0)
        self.assertEqual(equity.estimated_savings, 0.0)

    def test_equity_is_empty_without_a_subject_price_per_sqft(self):
        subject = Subject(key="S1", address_line="1 Test St", assessed_value=None, living_area=None)
        equity = summarize_equity(subject, [self._comp("C1", "400000", 2000.0)])

        self.assertIsNone(equity.subject_value_per_sqft)
        self.assertIsNone(equity.median_assessed_value)
        self.assertEqual(equity.qualifying_comp_count, 1)

    def test_recommendation_needs_three_comparables(self):
        comps = [self._comp("C1", "100000", 1000.0), self._comp("C2", "110000", 1000.0)]
        self.assertIsNone(recommend_protest(200.0, comps))

        comps.append(self._comp("C3", "120000", 1000.0))
        self.assertIsNotNone(recommend_protest(200.0, comps))

    def test_a_recommendation_from_an_average_score_below_50_is_weak_evidence(self):
        for scores, weak in (
            ((50.0, 50.0, 50.0), False),
            ((20.0, 60.0, 70.0), False),
            ((49.9, 49.9, 49.9), True),
            # The average, 49.97, is printed as 50.0 and is still below it.
            ((50.0, 50.0, 49.9), True),
            ((90.0, 20.0, 20.0), True),
        ):
            with self.subTest(scores=scores):
                comps = [self._comp(f"C{score}", "100000", 1000.0, score=score) for score in scores]
                self.assertIs(recommend_protest(200.0, comps).is_weak_evidence, weak)

    def test_a_weak_comparable_without_a_price_per_sqft_does_not_count(self):
        comps = [self._comp(f"C{number}", "100000", 1000.0, score=50.0) for number in range(3)]
        comps.append(self._comp("NOAREA", "100000", None, score=1.0))

        recommendation = recommend_protest(200.0, comps)

        self.assertEqual(recommendation.average_score, 50.0)
        self.assertFalse(recommendation.is_weak_evidence)


class BrazosGainsTheSharedPagesTests(TestCase):
    """Brazos previously had only search + report; the shared layer adds the rest."""

    def setUp(self):
        brazos_report_ready_subject()

    def test_comparables_page_renders(self):
        response = self.client.get(reverse("brazos_similar_properties", args=["000000010013"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "100 MAIN ST")
        # Brazos-specific vocabulary on a shared template.
        self.assertContains(response, "Property ID")
        self.assertContains(response, "Class Code")
        self.assertContains(response, "Similar Properties Found")

    def test_search_export_returns_csv(self):
        response = self.client.get(reverse("brazos_export_csv"), {"owner_name": "TARGET"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("Prop ID", response.content.decode().splitlines()[0])

    def test_search_export_requires_a_meaningful_filter(self):
        response = self.client.get(reverse("brazos_export_csv"))
        self.assertEqual(response.status_code, 400)

    def test_protest_csv_export_returns_csv(self):
        response = self.client.get(reverse("brazos_protest_analysis_export", args=["000000010013"]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("similarity_score", response.content.decode().splitlines()[0])

    def test_protest_pdf_export_returns_pdf(self):
        response = self.client.get(reverse("brazos_protest_analysis_pdf", args=["000000010013"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        body = response.content.decode("latin-1", errors="ignore")
        self.assertIn("Brazos County Property Tax Protest Evidence Report", body)
        self.assertIn("Property ID: 000000010013", body)


class NoLocationSubjectTests(TestCase):
    """A subject with no lat/long can't run comparable search -- every protest
    view must say so consistently rather than some silently degrading."""

    def setUp(self):
        PropertyRecord.objects.create(
            address="1 No Location St",
            city="Houston",
            zipcode="77001",
            owner_name="No Location Owner",
            account_number="NOLOC001",
            is_residential=True,
            is_data_ready=True,
            street_number="1",
            street_name="No Location St",
            assessed_value=300000,
            building_area=2000,
            latitude=None,
            longitude=None,
        )

    def test_html_report_shows_the_no_location_banner(self):
        response = self.client.get(reverse("protest_analysis", args=["NOLOC001"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not have location data")

    def test_csv_export_is_a_bad_request_not_a_silent_empty_file(self):
        response = self.client.get(reverse("protest_analysis_export", args=["NOLOC001"]))
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"does not have location data", response.content)

    def test_pdf_export_is_a_bad_request_not_a_silent_empty_report(self):
        response = self.client.get(reverse("protest_analysis_pdf", args=["NOLOC001"]))
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"does not have location data", response.content)


class DistrictNameTests(TestCase):
    """Two districts share an abbreviation, so each page names its own in full (#615)."""

    DISTRICTS = {
        "harris": "Harris County Appraisal District (HCAD)",
        "brazos": "Brazos Central Appraisal District (BCAD)",
        "brazoria": "Brazoria Central Appraisal District (BCAD)",
    }

    def test_every_page_about_a_property_names_the_district(self):
        for county, key, seed in REPORT_READY_SUBJECTS:
            slug = county.profile.slug
            line = f"This page uses {self.DISTRICTS[slug]} data."
            pages = {
                name: reverse(county.profile.url_name(name), args=[key])
                for name in ("similar_properties", "protest_analysis", "protest_analysis_pdf")
            }
            with self.subTest(slug):
                seed()
                self.assertContains(self.client.get(pages["similar_properties"]), line, count=1)
                report = self.client.get(pages["protest_analysis"])
                self.assertContains(report, self.DISTRICTS[slug], count=1)
                pdf = b"".join(self.client.get(pages["protest_analysis_pdf"])).decode("latin-1")
                escaped = self.DISTRICTS[slug].replace("(", "\\(").replace(")", "\\)")
                self.assertIn(f"Source: {escaped}", pdf)

                model = type(county.search_queryset({})[0])
                model.objects.update(latitude=None, longitude=None)
                for name in ("similar_properties", "protest_analysis"):
                    page = self.client.get(pages[name])
                    self.assertTrue(page.context["error"])
                    self.assertContains(page, line, count=1)


class HarrisPagesStillUseTheirOwnLabelsTests(TestCase):
    """Sharing the templates must not flatten each county's own vocabulary."""

    def setUp(self):
        harris_report_ready_subject()

    def test_harris_report_says_harris(self):
        response = self.client.get(reverse("protest_analysis", args=["SHARED001"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Harris County Appraisal District")
        self.assertContains(response, "HCAD")
        self.assertNotContains(response, "BCAD")
        # Harris calls its identifier an Account; Brazos calls it a Property ID.
        self.assertContains(response, "Account")

    def test_brazos_search_shows_its_coverage_caveat_and_harris_does_not(self):
        brazos = self.client.get(reverse("brazos_index"))
        self.assertContains(brazos, "Partial data")

        harris = self.client.get(reverse("index"))
        self.assertNotContains(harris, "Partial data")

    def test_brazos_search_says_its_values_come_from_the_certified_export(self):
        # The GIS shapefile's dollar values are not certified, so none is ever loaded.
        self.assertContains(
            self.client.get(reverse("brazos_index")),
            "Values and bedroom and bathroom counts come from BCAD&#x27;s certified export",
        )


class NavigationAndFooterTests(TestCase):
    """The navigation and the footer, on the About page and on every county's pages."""

    @classmethod
    def setUpTestData(cls):
        for _adapter, _key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()

    def _pages(self):
        """Each page's address, mapped to its parsed HTML."""
        urls = [reverse("about")]
        for adapter, key, _make_subject in REPORT_READY_SUBJECTS:
            urls.append(reverse(adapter.profile.url_name("index")))
            for route in ("similar_properties", "protest_analysis"):
                urls.append(reverse(adapter.profile.url_name(route), args=[key]))
        pages = {}
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            pages[url] = BeautifulSoup(response.content, "html.parser")
        return pages

    def test_every_navigation_link_leads_to_a_page(self):
        expected = [
            ("Home Values", "/"),
            ("Harris County", "/"),
            ("Brazos County", "/brazos/"),
            ("Brazoria County", "/brazoria/"),
            ("About", "/about/"),
        ]
        for url, page in self._pages().items():
            with self.subTest(page=url):
                links = page.nav.find_all("a")
                self.assertEqual(
                    [(" ".join(link.text.split()), link["href"]) for link in links], expected
                )
                self.assertNotIn("Contact", [link.text.strip() for link in page.find_all("a")])

    def test_the_footer_shows_the_year_of_the_clock(self):
        for year in (2031, 2032):
            with time_machine.travel(datetime(year, 6, 15, tzinfo=UTC)):
                pages = self._pages()
            for url, page in pages.items():
                with self.subTest(page=url, year=year):
                    self.assertIn(
                        f"\N{COPYRIGHT SIGN} {year} Home Values. All rights reserved.",
                        page.footer.text,
                    )


class PageCursorTests(TestCase):
    """A server-side cursor is planned to return many rows, however few are read from it.

    So a page that needs a few rows asks for them with a LIMIT, and opens a cursor only on
    the rows of the one property it shows.
    """

    #: A search that finds each county's report-ready subject.
    SEARCHES = {
        "harris": {"street_name": "Shared"},
        "brazos": {"owner_name": "TARGET"},
        "brazoria": {"owner_name": "TARGET"},
    }

    def test_no_page_opens_a_cursor_over_other_properties(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for _view, suffix, name in _ROUTES:
                on_property = "<str:key>" in suffix
                url = reverse(adapter.profile.url_name(name), args=[key] if on_property else [])
                search = {} if on_property else self.SEARCHES[adapter.profile.slug]
                with self.subTest(county=adapter.profile.slug, route=name):
                    with CaptureQueriesContext(connection) as captured:
                        response = self.client.get(url, search)

                    self.assertEqual(response.status_code, 200)
                    if not on_property:
                        self.assertContains(response, key)
                    cursors = [q["sql"] for q in captured if q["sql"].startswith("DECLARE")]
                    self.assertEqual([sql for sql in cursors if f"'{key}'" not in sql], [])


class UnchangedAssessmentHistoryTests(TestCase):
    """A history that never changed shows its one real value on the chart, in every county."""

    def test_chart_shows_only_the_real_value(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for year in (2023, 2024, 2025):
                AssessmentHistory.objects.create(
                    county=adapter.profile.slug,
                    account_number=key,
                    tax_year=year,
                    assessed_value=350000,
                )
            for route in ("similar_properties", "protest_analysis"):
                with self.subTest(county=adapter.profile.slug, route=route):
                    response = self.client.get(reverse(adapter.profile.url_name(route), args=[key]))

                    self.assertNotContains(response, "349,999")
                    page = response.content.decode()
                    chart = page.partition(" Value Trend")[2].partition("</svg>")[0]
                    self.assertEqual(re.findall(r"\$[\d,]+", chart), ["$350,000"])


class PpsfDistributionCardTests(TestCase):
    """The report's $/sqft distribution card, for comparables at chosen $/sqft values."""

    def _card(self, adapter, key, *comp_ppsf):
        """The card's HTML, from its heading to the section that follows it."""
        with patch.object(adapter, "find_comps", return_value=comparables_at(*comp_ppsf)):
            response = self.client.get(
                reverse(adapter.profile.url_name("protest_analysis"), args=[key])
            )
        page = response.content.decode()
        self.assertIn("How to Use This Analysis", page)
        return page.partition("Comparable $/Sqft Distribution")[2].partition(
            "How to Use This Analysis"
        )[0]

    def test_each_bar_holds_its_own_tooltip(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            with self.subTest(county=adapter.profile.slug):
                card = self._card(adapter, key, 120, 125, 125)

                bars = re.findall(r"<rect\b[^>]*>(.*?)</rect>", card, re.DOTALL)
                tooltips = [re.findall(r"<title>(.*?)</title>", bar) for bar in bars]
                self.assertEqual(len(bars), 10)
                self.assertEqual(tooltips[0], ["$120.00 - $120.50: 1 home"])
                self.assertEqual(tooltips[1], ["$120.50 - $121.00: 0 homes"])
                self.assertEqual(tooltips[-1], ["$124.50 - $125.00: 2 homes"])
                self.assertEqual([len(titles) for titles in tooltips], [1] * 10)
                self.assertEqual(card.count("<title"), 10)

    def _assess_subject_at(self, adapter, key, ppsf):
        """Reassess a report-ready subject, whose living area is 2,000 sqft."""
        subjects = {
            "harris": PropertyRecord.objects.filter(account_number=key),
            "brazos": PropertyAccount.objects.filter(prop_id=key),
            "brazoria": BrazoriaPropertyAccount.objects.filter(prop_id=key, tax_year=2025),
        }
        self.assertEqual(subjects[adapter.profile.slug].update(assessed_value=ppsf * 2000), 1)

    def _chart_labels(self, card):
        """Each label drawn in the chart, as its text mapped to its attributes."""
        return {
            " ".join(text.split()): dict(re.findall(r'([\w-]+)="([^"]*)"', attributes))
            for attributes, text in re.findall(r"<text\b([^>]*)>(.*?)</text>", card, re.DOTALL)
        }

    def _line(self, card, colour):
        """The attributes of the only line drawn in the given colour."""
        (attributes,) = re.findall(rf'<line\b([^>]*stroke="{colour}"[^>]*)>', card)
        return dict(re.findall(r'([\w-]+)="([^"]*)"', attributes))

    def _home_marker(self, card):
        """The attributes of the home's vertical line."""
        return self._line(card, "#dc2626")

    def _average_marker(self, card):
        """The attributes of the average's vertical line."""
        return self._line(card, "#2563eb")

    def test_a_home_outside_the_range_is_labelled_with_its_side_and_price(self):
        # Each label starts or ends at the edge its marker is on, so it runs into the chart.
        outside = {
            175: ("Your Home $175.00, above all comparables &rarr;", "374", "end"),
            90: ("&larr; Your Home $90.00, below all comparables", "0", "start"),
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for home, (label, x, anchor) in outside.items():
                self._assess_subject_at(adapter, key, home)
                with self.subTest(county=adapter.profile.slug, home=home):
                    card = self._card(adapter, key, 120, 124, 130)

                    labels = self._chart_labels(card)
                    self.assertIn(label, labels)
                    self.assertEqual(float(labels[label]["x"]), float(x))
                    self.assertEqual(labels[label]["text-anchor"], anchor)
                    # The label is long enough to reach the average's, so that has its own row.
                    self.assertGreaterEqual(
                        float(labels["Avg"]["y"]) - float(labels[label]["y"]), 11
                    )

    def test_a_home_inside_the_range_is_labelled_without_a_side(self):
        # 130.0025 prints as $130.00, the same as the highest comparable. The label is up to
        # 61 wide, so its middle stops 30.5 short of either end of the 374-wide chart.
        inside = {
            120: ("0.0", "30.5"),
            122: ("74.8", "74.8"),
            125: ("187.0", "187.0"),
            130: ("374.0", "343.5"),
            130.0025: ("374.0", "343.5"),
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for home, (marker_x, label_x) in inside.items():
                self._assess_subject_at(adapter, key, home)
                with self.subTest(county=adapter.profile.slug, home=home):
                    card = self._card(adapter, key, 120, 124, 130)

                    labels = self._chart_labels(card)
                    self.assertEqual(labels["Your Home"]["x"], label_x)
                    self.assertEqual(labels["Your Home"]["text-anchor"], "middle")
                    self.assertEqual(self._home_marker(card)["x1"], marker_x)
                    self.assertNotIn("all comparables", card)

    def test_a_home_close_to_the_average_has_a_row_to_itself(self):
        # The average is $124.67.
        rows = {122: ("12", "12", "18"), 125: ("12", "26", "18")}
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for home, (home_y, average_y, line_top) in rows.items():
                self._assess_subject_at(adapter, key, home)
                with self.subTest(county=adapter.profile.slug, home=home):
                    card = self._card(adapter, key, 120, 124, 130)

                    labels = self._chart_labels(card)
                    self.assertEqual(labels["Your Home"]["y"], home_y)
                    self.assertEqual(labels["Avg"]["y"], average_y)
                    self.assertEqual(self._home_marker(card)["y1"], line_top)

    def test_each_line_starts_below_its_own_label(self):
        spread = (120, 124, 130)
        # The average is $129.80 here and $120.20 there, within half its label of an edge.
        near_the_top, near_the_bottom = (120, *[130] * 49), (*[120] * 49, 130)
        # The y of the home's label and line, then of the average's.
        starts = {
            (122, spread): ("12", "18", "12", "18"),
            (125, spread): ("12", "18", "26", "32"),
            (124.7, spread): ("12", "32", "26", "32"),
            (175, spread): ("12", "18", "26", "32"),
            (90, spread): ("12", "18", "26", "32"),
            (135, near_the_top): ("12", "32", "26", "32"),
            (115, near_the_bottom): ("12", "32", "26", "32"),
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for (home, comparables), expected in starts.items():
                self._assess_subject_at(adapter, key, home)
                with self.subTest(county=adapter.profile.slug, home=home):
                    card = self._card(adapter, key, *comparables)

                    labels = self._chart_labels(card)
                    (home_label,) = [label for label in labels if "Your Home" in label]
                    self.assertEqual(
                        (
                            labels[home_label]["y"],
                            self._home_marker(card)["y1"],
                            labels["Avg"]["y"],
                            self._average_marker(card)["y1"],
                        ),
                        expected,
                    )

    def test_comparables_without_a_spread_get_a_sentence_instead_of_a_chart(self):
        comparables = {
            1: "The only comparable is assessed at $125.00/sqft.",
            4: "All 4 comparables are assessed at $125.00/sqft.",
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for home in (125, 175, 100):
                self._assess_subject_at(adapter, key, home)
                for count, sentence in comparables.items():
                    with self.subTest(county=adapter.profile.slug, home=home, comps=count):
                        card = self._card(adapter, key, *[125] * count)

                        text = " ".join(card.split())
                        self.assertIn(f"{sentence} Your home is at ${home}.00/sqft.", text)
                        self.assertNotIn("<rect", card)
                        self.assertNotIn("$126", card)
                        self.assertNotIn("Bars show", card)
                        self.assertNotIn("Average comparable", card)

    def test_sentence_says_which_side_of_a_single_price_the_home_is_on(self):
        endings = {
            (175, 1): "Your home is at $175.00/sqft. That is above the only comparable. </p>",
            (175, 4): "Your home is at $175.00/sqft. That is above all comparables. </p>",
            (100, 1): "Your home is at $100.00/sqft. That is below the only comparable. </p>",
            (100, 4): "Your home is at $100.00/sqft. That is below all comparables. </p>",
            (125, 1): "Your home is at $125.00/sqft. </p>",
            # Prints as $125.00, the same as the comparables.
            (125.0025, 4): "Your home is at $125.00/sqft. </p>",
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for (home, count), ending in endings.items():
                self._assess_subject_at(adapter, key, home)
                with self.subTest(county=adapter.profile.slug, home=home, comps=count):
                    card = self._card(adapter, key, *[125] * count)

                    self.assertIn(ending, " ".join(card.split()))

    def test_sentence_counts_only_comparables_that_have_a_price_per_sqft(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            with self.subTest(county=adapter.profile.slug):
                card = self._card(adapter, key, 125, 125, 0)

                self.assertIn("All 2 comparables are assessed at $125.00/sqft.", card)

    def test_no_comparables_gives_no_card(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            with self.subTest(county=adapter.profile.slug):
                self.assertEqual(self._card(adapter, key), "")


class FeaturesCellTests(TestCase):
    """The comparables table shows a long list of features in full, on a phone too (#671)."""

    LONG = "Balcony (2), Dock (2), Elevator (2), Fireplace (2), Garage, Generator (2), Pool"

    def features_cells(self, features: str) -> list[Tag]:
        """The Features cell of each row: the subject's, then those of two comparables."""
        cells = []
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            subject = adapter.get_subject(key)
            assert subject is not None
            subject = replace(subject, features=features)
            comps = [replace(comp, features=features) for comp in comparables_at(140, 150)]
            with (
                self.subTest(adapter.profile.slug),
                patch.object(adapter, "get_subject", return_value=subject),
                patch.object(adapter, "find_comps", return_value=comps),
            ):
                url = reverse(adapter.profile.url_name("similar_properties"), args=[key])
                page = BeautifulSoup(self.client.get(url).content, "lxml")
                [header] = page.find_all("th", string="Features")
                rows = header.find_parent("table").tbody.find_all("tr")
                self.assertEqual(len(rows), 3)
                cells += [row.find_all("td")[-1] for row in rows]
        self.assertEqual(len(cells), 9)
        return cells

    def test_the_text_wraps_and_the_column_keeps_a_readable_width(self):
        for cell in self.features_cells(self.LONG):
            self.assertEqual(cell.get_text(strip=True), self.LONG)
            self.assertNotIn("truncate", cell["class"])
            # Without a minimum, a phone shrinks the column to one word per line.
            self.assertIn("min-w-[16rem]", cell["class"])

    def test_a_home_without_features_says_none(self):
        for cell in self.features_cells("None"):
            self.assertEqual(cell.get_text(strip=True), "None")


class FeatureKindsTests(TestCase):
    """A comparable names as many kinds of feature as the subject, and counts the rest."""

    def give_every_home(self, kinds: Sequence[str]) -> None:
        """Every home of every county has one feature of each kind, and no others."""
        ExtraFeature.objects.all().delete()
        for prop in PropertyRecord.objects.all():
            for number, kind in enumerate(kinds, start=1):
                ExtraFeature.objects.create(
                    property=prop,
                    account_number=prop.account_number,
                    feature_number=number,
                    feature_code="X",
                    feature_description=kind,
                    is_active=True,
                )
        for accounts, model in (
            (PropertyAccount, PropertyExtraFeature),
            (BrazoriaPropertyAccount, BrazoriaPropertyExtraFeature),
        ):
            model.objects.all().delete()
            for prop_id in accounts.objects.values_list("prop_id", flat=True):
                for number, kind in enumerate(kinds, start=1):
                    model.objects.create(
                        prop_id=prop_id, tax_year=2025, detail_seq=number, feature_type=kind
                    )

    def assert_every_home_says(self, expected: str) -> None:
        for adapter, key in self.subjects:
            with self.subTest(county=adapter.profile.slug, expected=expected):
                subject = adapter.get_subject(key)
                found = [
                    *adapter.find_comps(key, max_distance_miles=10, max_results=10, min_score=0),
                    *adapter.find_closest_comps(key, max_distance_miles=10, max_results=3),
                ]
                self.assertGreater(len(found), 3)
                self.assertEqual({home.features for home in [subject, *found]}, {expected})

                url = reverse(adapter.profile.url_name("similar_properties"), args=[key])
                page = BeautifulSoup(self.client.get(url).content, "lxml")
                rows = page.find("th", string="Features").find_parent("table").tbody.find_all("tr")
                self.assertGreater(len(rows), 1)
                cells = [row.find_all("td")[-1].get_text(strip=True) for row in rows]
                self.assertEqual(set(cells), {expected})

    def setUp(self):
        self.subjects = (
            (harris_adapter, build_harris_residential_scenario()),
            (brazos_adapter, build_brazos_residential_scenario()),
            (brazoria_adapter, "000000010013"),
        )
        brazoria_report_ready_subject()

    def test_a_comparable_names_every_kind_up_to_ten(self):
        for count in (6, 10):
            kinds = [f"Kind {number:02d}" for number in range(1, count + 1)]
            self.give_every_home(kinds)
            self.assert_every_home_says(", ".join(kinds))

    def test_more_than_ten_kinds_end_with_the_number_left_out(self):
        # Two rows of one kind are one kind.
        kinds = [f"Kind {number:02d}" for number in range(1, 13)]
        self.give_every_home([*kinds, kinds[-1]])
        self.assert_every_home_says(", ".join(kinds[:10]) + ", +2 more")


class ComparableShortfallTests(TestCase):
    """A report-ready dossier with fewer than three comparables says so, in every county.

    Readiness stays real; only the comparables search is replaced so the number of
    comparables found at the chosen minimum score is exact.
    """

    NOTICE = "Comparable shortfall"

    def _get(self, adapter, route, key, count, **params):
        with patch.object(adapter, "find_comps", return_value=comparables_at(*[125] * count)):
            return self.client.get(
                reverse(adapter.profile.url_name(route), args=[key]), params or None
            )

    def test_report_page_states_the_shortfall_below_three_comparables(self):
        expected = {
            0: "no comparables meet the minimum score of 70",
            1: "only 1 comparable meets the minimum score of 70",
            2: "only 2 comparables meet the minimum score of 70",
        }
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for count, headline in expected.items():
                with self.subTest(county=adapter.profile.slug, comps=count):
                    response = self._get(adapter, "protest_analysis", key, count)
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, self.NOTICE)
                    self.assertContains(response, headline)
                    self.assertContains(response, "Lower the minimum score")

    def test_report_page_has_no_shortfall_at_three_or_more_comparables(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for count in (3, 4):
                with self.subTest(county=adapter.profile.slug, comps=count):
                    response = self._get(adapter, "protest_analysis", key, count)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, self.NOTICE)

    def test_equity_banner_still_renders_alongside_the_shortfall(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for count in (1, 2):
                with self.subTest(county=adapter.profile.slug, comps=count):
                    response = self._get(adapter, "protest_analysis", key, count)
                    self.assertContains(response, "Potential Equity Protest Case")
                    self.assertContains(response, f"the median of {count} comparable")

    def test_shortfall_at_the_lowest_minimum_score_does_not_suggest_lowering_it(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            with self.subTest(county=adapter.profile.slug):
                response = self._get(adapter, "protest_analysis", key, 1, min_score="52")
                self.assertContains(response, "only 1 comparable meets the minimum score of 52")
                self.assertContains(response, "already at its lowest setting")
                self.assertNotContains(response, "Lower the minimum score")

    def test_csv_export_states_the_shortfall_like_the_page(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for count in (0, 1, 2, 3):
                with self.subTest(county=adapter.profile.slug, comps=count):
                    response = self._get(adapter, "protest_analysis_export", key, count)
                    self.assertEqual(response.status_code, 200)
                    rows = list(csv.DictReader(io.StringIO(response.content.decode())))
                    shortfalls = {row["comparable_shortfall"] for row in rows}
                    if count >= 3:
                        self.assertEqual(len(rows), count)
                        self.assertEqual(shortfalls, {""})
                        continue
                    # A zero-comparable file still carries one row stating the shortfall.
                    self.assertEqual(len(rows), max(count, 1))
                    (notice,) = shortfalls
                    self.assertIn(self.NOTICE, notice)
                    self.assertIn("minimum score of 70", notice)
                    self.assertIn("Lower the minimum score", notice)
                    if count == 0:
                        self.assertEqual(rows[0]["address"], "")
                        self.assertEqual(rows[0]["similarity_score"], "")

    def test_pdf_export_states_the_shortfall_like_the_page(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            for count in (0, 1, 2, 3):
                with self.subTest(county=adapter.profile.slug, comps=count):
                    response = self._get(adapter, "protest_analysis_pdf", key, count)
                    self.assertEqual(response.status_code, 200)
                    body = response.content.decode("latin-1")
                    if count >= 3:
                        self.assertNotIn(self.NOTICE, body)
                        continue
                    self.assertIn(self.NOTICE, body)
                    self.assertIn("minimum score of 70", body)
                    self.assertIn("Lower the minimum score", body)


def harris_search_population():
    """One queryable Harris record and two that fail the residential/data-ready rule."""
    for account_number, is_residential, is_data_ready in (
        ("QUERYABLE1", True, True),
        ("UNREADY001", True, False),
        ("NONRESID01", False, True),
    ):
        PropertyRecord.objects.create(
            address=f"{account_number} Search St",
            zipcode="77001",
            owner_name="Search Owner",
            account_number=account_number,
            is_residential=is_residential,
            is_data_ready=is_data_ready,
        )
    return "77001", "QUERYABLE1", ("UNREADY001", "NONRESID01")


def brazoria_search_population():
    """One searchable Brazoria record, one outside the active year, one with no identity."""
    BrazoriaPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
    )
    for prop_id, tax_year, owner_name in (
        ("000000010001", 2025, "SEARCH OWNER"),
        ("000000090001", 2024, "SEARCH OWNER"),
        ("000000090002", 2025, ""),
    ):
        BrazoriaPropertyAccount.objects.create(
            prop_id=prop_id, tax_year=tax_year, owner_name=owner_name, situs_zip="77515"
        )
    return "77515", "000000010001", ("000000090001", "000000090002")


def brazos_search_population():
    """One searchable Brazos record, one outside the active year, one with no identity."""
    BrazosPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
        gis_source_year=2025,
    )
    for prop_id, tax_year, owner_name in (
        ("000000010001", 2025, "SEARCH OWNER"),
        ("000000090001", 2024, "SEARCH OWNER"),
        ("000000090002", 2025, ""),
    ):
        PropertyAccount.objects.create(
            prop_id=prop_id, tax_year=tax_year, owner_name=owner_name, situs_zip="77801"
        )
    return "77801", "000000010001", ("000000090001", "000000090002")


class SearchListsOnlyQueryableRecordsTests(TestCase):
    """Search rows link to the comparables and report pages, which serve only queryable
    records, so search must not list a record those pages would reject."""

    POPULATIONS = {
        harris_adapter.profile.slug: harris_search_population,
        brazos_adapter.profile.slug: brazos_search_population,
        brazoria_adapter.profile.slug: brazoria_search_population,
    }

    def test_every_county_declares_a_search_population(self):
        self.assertEqual(set(self.POPULATIONS), {adapter.profile.slug for adapter in ADAPTERS})

    def test_search_omits_records_that_are_not_queryable(self):
        for adapter in ADAPTERS:
            with self.subTest(county=adapter.profile.slug):
                zip_code, listed, unlisted = self.POPULATIONS[adapter.profile.slug]()
                response = self.client.get(
                    reverse(adapter.profile.url_name("index")), {"zip_code": zip_code}
                )
                self.assertContains(response, listed)
                for key in unlisted:
                    self.assertNotContains(response, key)


class LongTextWrapsTests(TestCase):
    """A long name, address or list is shown in full, on a phone too (#709)."""

    LONG = (
        "SAMPLE-TESTFAMILY JONATHAN ALEXANDER & MARGARETE ELIZABETH REVOCABLE LIVING TRUST DATED 1"
    )

    def assert_wraps(self, cell: Tag, text: str) -> None:
        self.assertEqual(cell.get_text(strip=True), text)
        self.assertNotIn("truncate", cell["class"])
        self.assertIn("break-words", cell["class"])
        # Without a minimum, a phone shrinks the column to one word per line.
        self.assertTrue([name for name in cell["class"] if name.startswith("min-w-[")], cell)
        self.assertTrue([name for name in cell["class"] if name.startswith("max-w-")], cell)
        # A phone cannot show a tooltip.
        self.assertFalse(cell.has_attr("title"))

    def test_the_owner_names_of_the_comparables_table(self):
        for adapter, key, make_subject in REPORT_READY_SUBJECTS:
            make_subject()
            subject = adapter.get_subject(key)
            assert subject is not None
            subject = replace(subject, owner_name=self.LONG)
            comps = [replace(comp, owner_name=self.LONG) for comp in comparables_at(140, 150)]
            with (
                self.subTest(adapter.profile.slug),
                patch.object(adapter, "get_subject", return_value=subject),
                patch.object(adapter, "find_comps", return_value=comps),
            ):
                url = reverse(adapter.profile.url_name("similar_properties"), args=[key])
                page = BeautifulSoup(self.client.get(url).content, "lxml")
                rows = page.find("th", string="Features").find_parent("table").tbody.find_all("tr")
                self.assertEqual(len(rows), 3)
                for row in rows:
                    _address, owner = row.find_all("td")[2].find_all("div")
                    self.assert_wraps(owner, self.LONG)

    def test_the_long_text_columns_of_the_search_results(self):
        for adapter in ADAPTERS:
            columns = adapter.profile.search_columns
            populate = SearchListsOnlyQueryableRecordsTests.POPULATIONS[adapter.profile.slug]
            zip_code, _listed, _unlisted = populate()
            results = [{c.key: text for c in columns if c.truncate} for text in (self.LONG, None)]
            with (
                self.subTest(adapter.profile.slug),
                patch.object(adapter, "search_rows", return_value=results),
            ):
                url = reverse(adapter.profile.url_name("index"))
                page = BeautifulSoup(self.client.get(url, {"zip_code": zip_code}).content, "lxml")
                rows = page.find("th", string="Actions").find_parent("table").tbody.find_all("tr")
                self.assertEqual(len(rows), 2)
                for row, text in zip(rows, (self.LONG, "–"), strict=True):
                    *cells, _actions = row.find_all("td")
                    for column, cell in zip(columns, cells, strict=True):
                        nowrap = "whitespace-nowrap" in cell["class"]
                        self.assertEqual(nowrap, not column.truncate, column.label)
                        if column.truncate:
                            self.assert_wraps(cell.div, text)
