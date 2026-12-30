"""Every surface says when the report year's history differs from the published values (#319).

Driven through the four shared routes against the real county adapters, with real records on
both sides of the comparison. The sentences are written out here as literals from the ticket.
"""

from __future__ import annotations

import csv
import io
from dataclasses import replace
from decimal import Decimal
from html import unescape
from typing import NamedTuple

from django.test import SimpleTestCase, TestCase
from django.utils.html import strip_tags

from counties.brazoria.models import PropertyAccount as BrazoriaPropertyAccount
from counties.brazos.models import PropertyAccount
from counties.common.contracts import Comp
from counties.common.exports import _pdf_text_width
from counties.common.tax_evaluation import history_difference_notice
from counties.common.tax_models import AssessmentHistory, PropertyJurisdictionExemption, TaxUnitRate
from counties.common.tests.test_pdf_comparable_cap import comps_best_first, pdf_pages, texts
from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    BRAZORIA,
    BRAZOS,
    COMPARABLES,
    CSV,
    HARRIS,
    PDF,
    REPORT,
    County,
    get,
    pdf_lines,
)
from counties.harris.models import PropertyRecord
from counties.harris.tests.test_readiness import publish_year

#: The part of the sentence no other text on these pages contains.
DIFFERS = "differ from the property values used in this report"


def difference(year: int) -> str:
    return (
        f"The {year} values in the assessment history differ from the property values used in "
        "this report. Confirm the current values with the appraisal district."
    )


class Printed(NamedTuple):
    """What each surface prints for one property."""

    report: str
    comparables: str
    pdf: str
    csv_cells: list[str]

    def counts(self, text: str) -> dict[str, int]:
        return {
            "report": self.report.count(text),
            "comparables": self.comparables.count(text),
            "pdf": self.pdf.count(text),
        }


def page_text(response) -> str:
    return " ".join(unescape(strip_tags(response.content.decode())).split())


def add_year(
    county: County, tax_year: int, *, assessed: str | None, appraised: str | None, **values
) -> None:
    """One stored history year of the county's subject. ``None`` is a value not on record."""
    AssessmentHistory.objects.create(
        county=county.slug,
        account_number=county.key,
        tax_year=tax_year,
        assessed_value=assessed,
        appraised_value=appraised,
        **values,
    )


class SurfaceTestCase(TestCase):
    maxDiff = None

    def print_all(self, county: County, comps: list[Comp] | None = None) -> Printed:
        comps = comparables_at(200, 200, 200) if comps is None else comps
        responses = {
            route: get(self.client, county, route, county.key, comps)
            for route in (REPORT, COMPARABLES, PDF, CSV)
        }
        for route, response in responses.items():
            self.assertEqual(response.status_code, 200, route)
        rows = list(csv.DictReader(io.StringIO(responses[CSV].content.decode())))
        self.assertEqual(len(rows), len(comps))
        return Printed(
            report=page_text(responses[REPORT]),
            comparables=page_text(responses[COMPARABLES]),
            pdf=" ".join(pdf_lines(responses[PDF])),
            csv_cells=[row["assessment_history_availability"] for row in rows],
        )

    def assert_every_surface_prints_once(self, county: County, notice: str) -> None:
        printed = self.print_all(county)

        self.assertEqual(printed.counts(notice), {"report": 1, "comparables": 1, "pdf": 1})
        self.assertEqual(set(printed.csv_cells), {notice})

    def assert_no_surface_states_a_difference(self, county: County) -> None:
        printed = self.print_all(county)

        self.assertEqual(printed.counts(DIFFERS), {"report": 0, "comparables": 0, "pdf": 0})
        self.assertNotIn(DIFFERS, " ".join(printed.csv_cells))


def harris_home(*, market: str = "500000", taxed: str = "500000", year: int | None = 2026) -> None:
    """The Harris subject with these published values, and a matching history the year before."""
    HARRIS.make_subject()
    if year is not None:
        publish_year(year)
    PropertyRecord.objects.filter(account_number=HARRIS.key).update(
        assessed_value=Decimal(market), value=Decimal(taxed)
    )
    add_year(HARRIS, 2025, assessed="450000", appraised="450000")


class HarrisTests(SurfaceTestCase):
    def test_a_market_value_lower_in_the_history_is_stated_on_every_surface(self):
        harris_home()
        add_year(HARRIS, 2026, assessed="470000", appraised="500000")

        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_a_market_value_higher_in_the_history_is_stated_the_same_way(self):
        harris_home()
        add_year(HARRIS, 2026, assessed="530000", appraised="500000")

        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_a_difference_in_the_value_after_the_cap_alone_is_stated(self):
        harris_home(taxed="275000")
        add_year(HARRIS, 2026, assessed="500000", appraised="265000", cap_account="Y")

        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_a_difference_in_the_market_value_column_no_page_prints_is_not_stated(self):
        harris_home()
        add_year(HARRIS, 2026, assessed="500000", appraised="500000", market_value="520000")

        self.assert_no_surface_states_a_difference(HARRIS)

        # The same row does differ once the value the pages print moves.
        AssessmentHistory.objects.filter(tax_year=2026).update(assessed_value=Decimal("520000"))
        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_without_a_recorded_source_year_nothing_is_compared(self):
        """The newest row may belong to another year than the published values."""
        harris_home(year=None)
        add_year(HARRIS, 2026, assessed="470000", appraised="470000")

        self.assert_no_surface_states_a_difference(HARRIS)

        publish_year(2026)
        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_a_gap_and_a_difference_are_joined_with_a_full_stop(self):
        harris_home()
        add_year(HARRIS, 2023, assessed="400000", appraised="400000")
        add_year(HARRIS, 2026, assessed="470000", appraised="470000")

        self.assert_every_surface_prints_once(
            HARRIS, f"Assessment history gaps: 2024. {difference(2026)}"
        )

    def test_a_report_year_without_a_value_keeps_todays_notice_alone(self):
        harris_home()
        for case in ("no row", "a row with no assessed value"):
            with self.subTest(case):
                if case != "no row":
                    add_year(HARRIS, 2026, assessed=None, appraised="470000")

                self.assert_every_surface_prints_once(HARRIS, "Assessment history gaps: 2026")
                self.assert_no_surface_states_a_difference(HARRIS)

        AssessmentHistory.objects.filter(tax_year=2026).update(assessed_value=Decimal("500000"))
        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_no_history_at_all_is_stated_although_the_history_card_is_hidden(self):
        harris_home()
        heading = "Assessment History</h3>"
        self.assertContains(get(self.client, HARRIS, COMPARABLES, HARRIS.key), heading)

        AssessmentHistory.objects.all().delete()

        self.assertNotContains(get(self.client, HARRIS, COMPARABLES, HARRIS.key), heading)
        self.assert_every_surface_prints_once(
            HARRIS,
            "Assessment history unavailable. Qualified property evidence remains available.",
        )

    def test_equal_values_print_no_notice_on_any_surface(self):
        harris_home()
        add_year(HARRIS, 2026, assessed="500000", appraised="500000")

        for route in (REPORT, COMPARABLES):
            response = get(self.client, HARRIS, route, HARRIS.key, comparables_at(200, 200, 200))
            self.assertEqual(response.context["history_notice"], "")
            self.assertNotContains(response, "bg-amber-50 p-4 text-sm")
        printed = self.print_all(HARRIS)
        self.assertEqual(set(printed.csv_cells), {""})
        self.assertNotIn("Confirm the current values", printed.pdf)

        AssessmentHistory.objects.filter(tax_year=2026).update(assessed_value=Decimal("500000.01"))
        self.assert_every_surface_prints_once(HARRIS, difference(2026))

    def test_a_csv_without_comparables_stays_a_shortfall_row_alone(self):
        harris_home()
        add_year(HARRIS, 2026, assessed="470000", appraised="470000")

        response = get(self.client, HARRIS, CSV, HARRIS.key, [])

        (row,) = csv.DictReader(io.StringIO(response.content.decode()))
        self.assertEqual({column for column, cell in row.items() if cell}, {"comparable_shortfall"})
        self.assertContains(get(self.client, HARRIS, REPORT, HARRIS.key, []), difference(2026))


class PdfPageTests(TestCase):
    """The PDF keeps every line inside the page, on a second page when the first is full."""

    #: A 612pt page with a 72pt margin on each side.
    TEXT_WIDTH = 468

    def setUp(self):
        """A capped home: $500,000 market value, taxed on $275,000, 10% over the year before."""
        HARRIS.make_subject()
        publish_year(2026)
        PropertyRecord.objects.filter(account_number=HARRIS.key).update(
            assessed_value=Decimal("500000"), value=Decimal("275000")
        )
        for tax_year in range(2022, 2026):
            add_year(HARRIS, tax_year, assessed="500000", appraised="250000", cap_account="N")
        add_year(HARRIS, 2026, assessed="500000", appraised="275000", cap_account="Y")
        for code in "AB":
            TaxUnitRate.objects.create(
                county="harris", tax_year=2026, tax_unit_code=code, adopted_rate=Decimal("0.01")
            )
            PropertyJurisdictionExemption.objects.create(
                county="harris",
                account_number=HARRIS.key,
                tax_year=2026,
                tax_unit_code=code,
                taxable_value=Decimal("275000"),
            )

    def pages(self) -> list[list[tuple[str, int]]]:
        # A median above the taxed value prints the longest explanation of a complete report.
        comps = [replace(comp, assessed_value=Decimal("400000")) for comp in comps_best_first(12)]
        response = get(self.client, HARRIS, PDF, HARRIS.key, comps)
        self.assertEqual(response.status_code, 200)
        return pdf_pages(response.content)

    def test_a_difference_moves_a_full_report_onto_a_second_page_and_loses_no_line(self):
        one_page = self.pages()
        self.assertEqual(len(one_page), 1)
        self.assertIn("Estimated Annual Savings: $0.00", texts(one_page[0]))

        AssessmentHistory.objects.filter(tax_year=2026).update(assessed_value=Decimal("470000"))
        two_pages = self.pages()

        self.assertEqual(len(two_pages), 2)
        for page in two_pages:
            for line, height in page:
                self.assertLessEqual(_pdf_text_width(line), self.TEXT_WIDTH, line)
                self.assertGreaterEqual(height, 72, line)
        before = texts(one_page[0])
        after = [line for page in two_pages for line in texts(page)]
        start = after.index("Property Source Year: 2026") + 1
        added = len(after) - len(before)
        self.assertEqual(" ".join(after[start : start + added]), difference(2026))
        # The 2026 history line states the changed value. Every other line is as it was.
        self.assertEqual(
            [line for line in after[:start] + after[start + added :] if line[:5] != "2026:"],
            [line for line in before if line[:5] != "2026:"],
        )


class BcadTests(SurfaceTestCase):
    """A BCAD subject has no market value of its own, so only the value after any cap counts."""

    COUNTIES = ((BRAZOS, PropertyAccount), (BRAZORIA, BrazoriaPropertyAccount))

    def setUp(self):
        for county, _accounts in self.COUNTIES:
            county.make_subject()

    def test_a_different_history_value_is_stated_on_every_surface_with_its_own_year(self):
        for county, _accounts in self.COUNTIES:
            with self.subTest(county=county.slug):
                add_year(county, 2025, assessed="290000", appraised="310000")

                self.assert_every_surface_prints_once(county, difference(2025))

    def test_values_before_the_cap_are_not_compared(self):
        for county, accounts in self.COUNTIES:
            with self.subTest(county=county.slug):
                accounts.objects.filter(prop_id=county.key).update(total_value=Decimal("650000"))
                add_year(county, 2025, assessed="300000", appraised="310000", market_value="700000")

                self.assert_no_surface_states_a_difference(county)

                AssessmentHistory.objects.filter(county=county.slug).update(
                    assessed_value=Decimal("310000")
                )
                self.assert_every_surface_prints_once(county, difference(2025))


class ComparisonTests(SimpleTestCase):
    """Which pairs of values count as different, without a database column's rounding."""

    def notice(self, row: dict, **published) -> str:
        published = {
            "market_value": Decimal("500000"),
            "taxed_value": Decimal("275000"),
        } | published
        history = [{"tax_year": 2026} | row, {"tax_year": 2025, "assessed_value": Decimal("1")}]
        return history_difference_notice(history, 2026, **published)

    def test_values_equal_to_the_cent_do_not_differ(self):
        same = {"assessed_value": Decimal("500000.004"), "capped_value": Decimal("274999.996")}
        cent_off = {"assessed_value": Decimal("500000.01"), "capped_value": Decimal("275000")}

        self.assertEqual(self.notice(same), "")
        self.assertEqual(self.notice(cent_off), difference(2026))

    def test_a_float_equals_the_same_decimal(self):
        row = {"assessed_value": Decimal("500000.10"), "capped_value": Decimal("275000.10")}

        self.assertEqual(self.notice(row, market_value=500000.1, taxed_value=275000.1), "")
        self.assertEqual(
            self.notice(row, market_value=500000.1, taxed_value=275000.2), difference(2026)
        )

    def test_a_pair_with_an_empty_side_is_not_compared(self):
        full = {"assessed_value": Decimal("500000"), "capped_value": Decimal("275000")}
        for case, row, published in (
            ("no value after the cap in the history", full | {"capped_value": None}, {}),
            ("no market value on the record", full, {"market_value": None}),
            ("no taxed value on the record", full, {"taxed_value": None}),
        ):
            with self.subTest(case):
                self.assertEqual(self.notice(row, **published), "")

    def test_an_empty_pair_does_not_hide_a_difference_in_the_other(self):
        row = {"assessed_value": Decimal("470000"), "capped_value": None}

        self.assertEqual(self.notice(row), difference(2026))
        self.assertEqual(
            self.notice(
                {"assessed_value": Decimal("470000"), "capped_value": Decimal("265000")},
                market_value=None,
            ),
            difference(2026),
        )

    def test_a_row_without_an_assessed_value_is_a_gap_and_not_a_difference(self):
        row = {"assessed_value": None, "capped_value": Decimal("265000")}

        self.assertEqual(self.notice(row), "")
        self.assertEqual(self.notice(row | {"assessed_value": Decimal("500000")}), difference(2026))

    def test_an_unavailable_brazos_year_has_no_capped_value_key(self):
        self.assertEqual(self.notice({"assessed_value": None}), "")

    def test_zero_is_a_value(self):
        zero = Decimal("0")

        self.assertEqual(
            self.notice({"assessed_value": zero, "capped_value": Decimal("275000")}),
            difference(2026),
        )
        self.assertEqual(
            self.notice(
                {"assessed_value": Decimal("500000"), "capped_value": Decimal("275000")},
                taxed_value=zero,
            ),
            difference(2026),
        )
        self.assertEqual(
            self.notice(
                {"assessed_value": zero, "capped_value": zero}, market_value=zero, taxed_value=zero
            ),
            "",
        )
