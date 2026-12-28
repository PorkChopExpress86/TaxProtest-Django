"""What the report's tax step is given, and what a reader sees of it (spec #562).

Driven through the shared report page, CSV and PDF with real records of both counties. Only the
comparables are given.
"""

from __future__ import annotations

import csv
import io
import re
from html import unescape

from django.test import TestCase

from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    CSV,
    HARRIS,
    PDF,
    REPORT,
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
            [row["tax_impact_warnings"] for row in rows],
            [f"{NO_RATES} | {NO_JURISDICTION_ROWS}"] * len(COMPS),
        )

    def test_the_pdf_joins_them(self):
        lines = pdf_lines(get(self.client, HARRIS, PDF, HARRIS.key, COMPS))

        section = " ".join(lines[lines.index("Tax Impact (Estimated)") :])
        self.assertTrue(
            section.endswith(f" Warnings: {NO_RATES} | {NO_JURISDICTION_ROWS}"), section
        )
