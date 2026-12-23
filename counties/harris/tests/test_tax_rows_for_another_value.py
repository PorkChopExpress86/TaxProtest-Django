"""A Harris report shows no tax totals when its tax rows are for another property value (#336).

Driven through the shared report page, CSV and PDF with real records. Only the comparables
are given, so that each home has a known median. Every unit is taxed at 1%, and the expected
amounts and sentences are literals from the ticket.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from html import unescape

from django.test import TestCase
from django.utils.html import strip_tags

from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_cap_explanation_surfaces import (
    UNITS_DIFFER,
    capped_harris_subject,
    harris_unit,
)
from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    CSV,
    HARRIS,
    PDF,
    REPORT,
    get,
    pdf_lines,
)
from counties.harris.etl_pipeline.candidate import outcome_populations
from counties.harris.models import PropertyRecord

ANOTHER_VALUE = (
    "The tax records for this year use a different property value than this report, so no tax "
    "estimate is shown. Confirm the current values with the appraisal district."
)
NO_BASE = "One or more units are missing current taxable/assessed value."
PARTIAL = "Tax impact is partial because one or more required inputs were missing."
REINVESTMENT_ZONE = "010"
DOLLAR_TOTALS = {
    "page": ("Current Taxes Owed", "Taxes at Median Assessed Value", "Estimated Annual Savings"),
    "pdf": ("Current Taxes Owed:", "Median-Scenario Taxes Owed:", "Estimated Annual Savings:"),
}

#: Medians for the 2,000 sqft subject.
MEDIAN_290K = comparables_at(145, 145, 145)
MEDIAN_460K = comparables_at(230, 230, 230)
MEDIAN_480K = comparables_at(240, 240, 240)


def uncapped_home(value: str) -> None:
    """SHARED001 with ``value`` as both its market value and its value after any cap."""
    capped_harris_subject(value, cap="N")
    PropertyRecord.objects.filter(account_number=HARRIS.key).update(assessed_value=Decimal(value))
    AssessmentHistory.objects.filter(account_number=HARRIS.key, tax_year=2026).update(
        assessed_value=Decimal(value), market_value=Decimal(value)
    )


class TaxRowsForAnotherValueTests(TestCase):
    def page_card(self, comps) -> str:
        """The report page's Tax Impact card, up to the end of its unit table."""
        response = get(self.client, HARRIS, REPORT, HARRIS.key, comps)
        self.assertEqual(response.status_code, 200)
        return response.content.decode().split(">Tax Impact</h2>", 1)[1].split("</table>", 1)[0]

    def pdf_section(self, comps) -> str:
        """The PDF's Tax Impact lines, joined."""
        lines = pdf_lines(get(self.client, HARRIS, PDF, HARRIS.key, comps))
        return " ".join(lines[lines.index("Tax Impact (Estimated)") + 1 :])

    def csv_rows(self, comps) -> list[dict[str, str]]:
        response = get(self.client, HARRIS, CSV, HARRIS.key, comps)
        self.assertEqual(response.status_code, 200)
        return list(csv.DictReader(io.StringIO(response.content.decode())))

    def assert_complete(self, comps, savings: str) -> None:
        with self.subTest(surface="page"):
            card = self.page_card(comps)
            self.assertEqual(strip_tags(card.split("</span>", 1)[0]).strip(), "Complete")
            self.assertIn(f">${savings}</p>", card)
            self.assertNotIn("⚠", card)
        with self.subTest(surface="csv"):
            rows = self.csv_rows(comps)
            self.assertEqual(len(rows), len(comps))
            for row in rows:
                self.assertEqual(row["tax_impact_completeness"], "complete")
                self.assertEqual(row["estimated_tax_savings"], savings)
                self.assertEqual(row["tax_impact_warnings"], "")
        with self.subTest(surface="pdf"):
            section = self.pdf_section(comps)
            self.assertTrue(section.startswith("Tax Year Used: 2026 (complete) "), section)
            self.assertIn(f"Estimated Annual Savings: ${savings} ", section)
            self.assertNotIn("Warnings:", section)

    def assert_withheld(self, comps) -> None:
        with self.subTest(surface="page"):
            card = self.page_card(comps)
            badge, rest = card.split("</span>", 1)
            self.assertEqual(strip_tags(badge).strip(), "Missing")
            for label in DOLLAR_TOTALS["page"]:
                self.assertNotIn(label, rest)
            self.assertNotIn("$", rest)
            warnings = re.findall(r"<p[^>]*>⚠ (.*?)</p>", rest)
            self.assertEqual([unescape(text) for text in warnings], [ANOTHER_VALUE])
            self.assertNotIn("<td", rest)
        with self.subTest(surface="csv"):
            rows = self.csv_rows(comps)
            self.assertEqual(len(rows), len(comps))
            for row in rows:
                self.assertEqual(row["tax_impact_completeness"], "missing")
                self.assertEqual(row["current_tax_owed"], "")
                self.assertEqual(row["median_tax_owed"], "")
                self.assertEqual(row["estimated_tax_savings"], "")
                self.assertEqual(row["tax_impact_warnings"], ANOTHER_VALUE)
        with self.subTest(surface="pdf"):
            section = self.pdf_section(comps)
            self.assertTrue(section.startswith("Tax Year Used: 2026 (missing) "), section)
            for label in DOLLAR_TOTALS["pdf"]:
                self.assertNotIn(label, section)
            self.assertNotIn("$", section)
            self.assertTrue(section.endswith(f" Warnings: {ANOTHER_VALUE}"), section)

    def test_every_unit_on_a_higher_value_than_the_published_one(self):
        """The issue's case: $800 of savings was shown where the published value gives $200."""
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", "500000", whole="500000")

        self.assert_withheld(MEDIAN_460K)

    def test_a_partial_unit_does_not_keep_the_totals(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", "150000", whole="500000")

        self.assert_withheld(MEDIAN_460K)

    def test_every_unit_on_a_lower_value_than_the_published_one(self):
        uncapped_home("500000")
        harris_unit("U1", "470000", whole="470000")
        harris_unit("U2", "470000", whole="470000")

        self.assert_withheld(MEDIAN_480K)

    def test_a_capped_home_is_compared_after_its_cap(self):
        capped_harris_subject("275000")
        harris_unit("U1", "300000", whole="300000")
        harris_unit("U2", "300000", whole="300000")

        self.assert_withheld(MEDIAN_290K)

    def test_tax_rows_on_the_market_value_of_a_capped_home(self):
        capped_harris_subject("275000")
        harris_unit("U1", "500000", whole="500000")

        self.assert_withheld(MEDIAN_290K)

    def test_a_published_value_of_zero_is_a_value(self):
        capped_harris_subject("0", cap="N")
        harris_unit("U1", "500000", whole="500000")

        self.assert_withheld(MEDIAN_460K)

    def test_a_unit_base_of_zero_is_a_value(self):
        uncapped_home("470000")
        harris_unit("U1", "0", whole="0")

        self.assert_withheld(MEDIAN_460K)

    def test_a_unit_with_no_value_leaves_the_others_to_decide(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", None)

        self.assert_withheld(MEDIAN_460K)

    def test_a_unit_that_levies_no_tax_does_not_keep_the_totals(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit(REINVESTMENT_ZONE, "470000", whole="470000", levies=False)

        self.assert_withheld(MEDIAN_460K)

    def test_a_partial_unit_whose_base_equals_the_published_value_does_not_keep_the_totals(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", "470000", whole="500000")

        self.assert_withheld(MEDIAN_460K)

    def test_a_partial_unit_of_the_published_value_is_priced(self):
        uncapped_home("470000")
        harris_unit("U1", "470000", whole="470000")
        harris_unit("U2", "141000", whole="470000")

        self.assert_complete(MEDIAN_460K, "130.00")

    def test_one_unit_on_the_published_value_keeps_the_totals(self):
        capped_harris_subject("275000")
        harris_unit("U1", "275000", whole="275000")
        harris_unit("U2", "300000", whole="300000")

        self.assert_complete(MEDIAN_290K, "0.00")
        self.assertIn(UNITS_DIFFER, self.pdf_section(MEDIAN_290K))

    def test_a_home_with_only_partial_units_is_not_compared(self):
        """The rounded share gives the whole value only roughly, here $100 too low."""
        uncapped_home("470000")
        harris_unit("U1", "141000", whole="469900")

        self.assert_complete(MEDIAN_460K, "29.71")

    def test_a_unit_with_no_whole_value_counts_as_covering_the_whole_property(self):
        uncapped_home("470000")
        harris_unit("U1", "470000")
        harris_unit("U2", "470000")

        self.assert_complete(MEDIAN_460K, "200.00")

    def test_no_value_after_any_cap_is_not_compared(self):
        uncapped_home("500000")
        PropertyRecord.objects.filter(account_number=HARRIS.key).update(value=None)
        harris_unit("U1", "500000", whole="500000")

        self.assert_complete(MEDIAN_460K, "400.00")

    def assert_page_warnings(self, comps, completeness: str, *warnings: str) -> None:
        impact = get(self.client, HARRIS, REPORT, HARRIS.key, comps).context["tax_impact"]
        self.assertEqual(impact.completeness, completeness)
        self.assertEqual(impact.warnings, list(warnings))

    def test_a_unit_with_no_value_beside_one_on_the_published_value_is_partial(self):
        uncapped_home("470000")
        harris_unit("U1", "470000", whole="470000")
        harris_unit("U2", None)

        self.assert_page_warnings(MEDIAN_460K, "partial", NO_BASE, PARTIAL)

    def test_no_unit_with_a_value_is_not_compared(self):
        uncapped_home("470000")
        harris_unit("U1", None)

        self.assert_page_warnings(MEDIAN_460K, "partial", NO_BASE, PARTIAL)

    def test_a_report_with_no_median_states_only_the_other_value(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")

        self.assert_page_warnings([], "missing", ANOTHER_VALUE)

    def test_a_home_that_is_not_tax_ready_keeps_that_reason(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", "500000", whole="500000", levies=False)

        self.assert_page_warnings(
            MEDIAN_460K, "missing", "Adopted 2026 rate unavailable for taxing unit U2"
        )

    def test_readiness_and_coverage_still_count_the_home(self):
        uncapped_home("470000")
        harris_unit("U1", "500000", whole="500000")
        harris_unit("U2", "500000", whole="500000")

        self.assertIn(HARRIS.key, outcome_populations(2026)["tax"].eligible)
        self.assertTrue(HARRIS.adapter.capabilities(HARRIS.key).tax_impact_ready)
        self.assert_page_warnings(MEDIAN_460K, "missing", ANOTHER_VALUE)
