"""What the report's tax step is given, and what a reader sees of it (spec #562).

Driven through the shared report page, CSV and PDF with real records of every county. Only the
comparables are given. The tax-ready case uses Harris and Brazos.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from html import unescape

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    BRAZOS,
    COUNTIES,
    CSV,
    HARRIS,
    PDF,
    REPORT,
    County,
    get,
    pdf_lines,
)
from counties.harris.tests.test_readiness import publish_year

COMPS = comparables_at(145, 145, 145)
NO_RATES = "No adopted 2026 tax rates have been imported"
NO_JURISDICTION_ROWS = "No 2026 jurisdiction and exemption rows have been imported"


class TwoMissingTaxInputsTests(TestCase):
    """Two reasons are two warnings: two lines on the page, joined with " | " elsewhere."""

    def setUp(self):
        HARRIS.make_subject()
        publish_year(2026)

    def test_the_page_shows_each_on_its_own_line(self):
        response = get(self.client, HARRIS, REPORT, HARRIS.key, COMPS)

        card = response.content.decode().split(">Tax Impact</h2>", 1)[1].split("<table", 1)[0]
        warnings = [unescape(text) for text in re.findall(r"<p[^>]*>⚠ (.*?)</p>", card)]
        self.assertEqual(warnings, [NO_RATES, NO_JURISDICTION_ROWS])

    def test_the_csv_joins_them(self):
        response = get(self.client, HARRIS, CSV, HARRIS.key, COMPS)

        rows = list(csv.DictReader(io.StringIO(response.content.decode())))
        self.assertEqual(
            [(row["tax_year_used"], row["tax_impact_warnings"]) for row in rows],
            [("2026", f"{NO_RATES} | {NO_JURISDICTION_ROWS}")] * len(COMPS),
        )

    def test_the_pdf_joins_them(self):
        lines = pdf_lines(get(self.client, HARRIS, PDF, HARRIS.key, COMPS))

        section = " ".join(lines[lines.index("Tax Impact (Estimated)") :])
        self.assertIn(" Tax Year Used: 2026 (missing) ", section)
        self.assertTrue(
            section.endswith(f" Warnings: {NO_RATES} | {NO_JURISDICTION_ROWS}"), section
        )


class ReadinessIsJudgedOnceTests(TestCase):
    """One report counts the report pool once: each count is one judgement of readiness."""

    def setUp(self):
        for county in COUNTIES:
            county.make_subject()
        publish_year(2026)

    def assert_one_pool_count(self, county: County, completeness: str) -> None:
        for route in (REPORT, CSV, PDF):
            with self.subTest(county=county.slug, route=route):
                with CaptureQueriesContext(connection) as queries:
                    response = get(self.client, county, route, county.key, COMPS)

                self.assertEqual(response.status_code, 200)
                pool_counts = [
                    query["sql"]
                    for query in queries
                    if "COUNT(" in query["sql"] and "LIMIT 4)" in query["sql"]
                ]
                self.assertEqual(len(pool_counts), 1, pool_counts)
        page = get(self.client, county, REPORT, county.key, COMPS)
        self.assertEqual(page.context["tax_impact"].completeness, completeness)

    def test_for_a_home_that_is_not_tax_ready(self):
        for county in COUNTIES:
            self.assert_one_pool_count(county, "missing")

    def test_for_a_tax_ready_home(self):
        for county, year in ((HARRIS, 2026), (BRAZOS, 2025)):
            TaxUnitRate.objects.create(
                county=county.slug, tax_year=year, tax_unit_code="A", adopted_rate=Decimal("0.01")
            )
            PropertyJurisdictionExemption.objects.create(
                county=county.slug,
                tax_year=year,
                account_number=county.key,
                tax_unit_code="A",
                taxable_value=Decimal("300000"),
            )
            self.assert_one_pool_count(county, "complete")
