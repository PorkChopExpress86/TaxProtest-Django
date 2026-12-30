"""The report page, CSV and PDF state one cap explanation, read from real records (#293).

Driven through the shared routes against the real county adapters, as the characterization
pins are. The choice between cases is tested in ``test_cap_explanation.py``. The sentences
are written out here as literals from the ticket.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from html import unescape
from pathlib import Path

from django.test import SimpleTestCase, TestCase

from counties.common.tax_models import AssessmentHistory, PropertyJurisdictionExemption, TaxUnitRate
from counties.common.tests.test_shared_pages import comparables_at
from counties.common.tests.test_shared_route_characterization import (
    BRAZORIA,
    BRAZOS,
    CSV,
    HARRIS,
    PDF,
    REPORT,
    County,
    get,
    pdf_lines,
    tax_impact_as,
)
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.tests.test_readiness import publish_year

MISSING = (
    "A win cannot be related to the taxable value for this year, because the property record "
    "has no market or taxed value."
)
ALREADY_BELOW = (
    "The comparable median is not below the market value, so the comparables do not support a "
    "reduction."
)
DIRECT = (
    "A win at the comparable median would lower the taxable value for this year, before "
    "exemptions."
)
UNITS_DIFFER = (
    "The tax records for one or more taxing units use a higher value than the property record, "
    "so a win at the comparable median may lower the tax for those units. Confirm the current "
    "values with the appraisal district."
)
NO_TAX_SAVING_NOTE = (
    "Exemptions, rounding or a different value in the tax records leave no estimated tax saving."
)
NOT_BELOW_TAXED_VALUE = (
    "The comparable median is not below the value this property is already taxed on, so a win "
    "at that median would not lower the taxable value for this year."
)
COUNTY_CAP_NOTE = "County records show that a value cap lowered that value."
CAP_NOT_KNOWN = (
    "This property is already taxed on a value below market. A win at the comparable median "
    "would not lower the taxable value for this year."
)
CAP_HOLDS = (
    "A cap already holds the taxed value below market, so a win at the comparable median would "
    "not lower the taxable value for this year."
)
BLOCKED = f"{CAP_HOLDS} It may limit the increase next year."
COSMETIC = (
    f"{CAP_HOLDS} It is not expected to change it next year either, because the median is not "
    "below the most the cap allows. New improvements can raise that limit."
)
BLOCKED_CAP_ENDS = (
    f"{CAP_HOLDS} It may matter next year, because the 20% cap ends after 2026 under current law."
)

#: A median of $400,000 for the 2,000 sqft subjects.
MEDIAN_400K = comparables_at(200, 200, 200)


def page_explanation(response) -> str:
    """The explanation the report page prints in its Tax Impact card."""
    card = response.content.decode().split(">Tax Impact</h2>", 1)[1].split("<table", 1)[0]
    (text,) = re.findall(r'<p id="cap-explanation"[^>]*>(.*?)</p>', card, flags=re.S)
    return unescape(text)


def csv_explanation(response) -> str:
    """The explanation every comparable row of the CSV repeats, from its last column."""
    rows = list(csv.reader(io.StringIO(response.content.decode())))
    assert rows[0][-1] == "cap_explanation"
    (text,) = {row[-1] for row in rows[1:]}
    return text


def pdf_explanation(response) -> str:
    """The PDF's lines between the tax totals, or the withheld notice, and the warnings."""
    lines = pdf_lines(response)
    section = lines[lines.index("Tax Impact (Estimated)") + 1 :]
    totals_end = max(
        index
        for index, line in enumerate(section)
        if line.startswith("Estimated Annual Savings:")
        or line == "exemption, and rate inputs are complete."
    )
    explanation = []
    for line in section[totals_end + 1 :]:
        if line.startswith("Warnings:"):
            break
        explanation.append(line)
    return " ".join(explanation)


class SurfaceTestCase(TestCase):
    def assert_every_surface_states(self, county: County, comps, text: str) -> None:
        for route, printed in (
            (REPORT, page_explanation),
            (CSV, csv_explanation),
            (PDF, pdf_explanation),
        ):
            with self.subTest(county=county.slug, route=route):
                response = get(self.client, county, route, county.key, comps)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(printed(response), text)


def capped_harris_subject(taxed: str = "275000", *, cap: str = "Y", year: int = 2026) -> None:
    """SHARED001 with a $500,000 market value, taxed on ``taxed`` after $250,000 the year before."""
    HARRIS.make_subject()
    publish_year(2026)
    PropertyRecord.objects.filter(account_number=HARRIS.key).update(
        assessed_value=Decimal("500000"), value=Decimal(taxed)
    )
    for tax_year, appraised, flag in ((year, taxed, cap), (year - 1, "250000", "N")):
        AssessmentHistory.objects.create(
            county="harris",
            account_number=HARRIS.key,
            tax_year=tax_year,
            assessed_value=Decimal("500000"),
            appraised_value=Decimal(appraised),
            market_value=Decimal("500000"),
            cap_account=flag,
        )


class HarrisCappedHomeTests(SurfaceTestCase):
    def test_every_surface_states_one_explanation_whatever_the_tax_completeness(self):
        capped_harris_subject()
        # The stubbed complete and partial results hold a unit whose value falls at the median.
        for completeness, text in (
            ("complete", UNITS_DIFFER),
            ("partial", UNITS_DIFFER),
            ("missing", COSMETIC),
        ):
            with self.subTest(tax=completeness), tax_impact_as(HARRIS, completeness):
                self.assert_every_surface_states(HARRIS, MEDIAN_400K, text)

    def test_a_home_on_the_twenty_percent_limit_is_told_that_cap_ends(self):
        capped_harris_subject("300000")

        self.assert_every_surface_states(HARRIS, MEDIAN_400K, BLOCKED_CAP_ENDS)

    def test_no_row_for_the_report_year_leaves_the_cap_unknown(self):
        capped_harris_subject(year=2025)

        self.assert_every_surface_states(HARRIS, MEDIAN_400K, CAP_NOT_KNOWN)

    def test_a_row_that_reports_no_cap_leaves_the_cap_unknown(self):
        capped_harris_subject(cap="N")

        self.assert_every_surface_states(HARRIS, MEDIAN_400K, CAP_NOT_KNOWN)

    def test_a_flagged_row_that_rose_15_percent_leaves_the_cap_unknown(self):
        capped_harris_subject("287500")

        self.assert_every_surface_states(HARRIS, MEDIAN_400K, CAP_NOT_KNOWN)

    def test_an_appraised_value_that_differs_from_the_taxed_value_leaves_the_cap_unknown(self):
        capped_harris_subject()
        PropertyRecord.objects.filter(account_number=HARRIS.key).update(value=Decimal("274000"))

        self.assert_every_surface_states(HARRIS, MEDIAN_400K, CAP_NOT_KNOWN)

    def test_an_empty_market_value_is_not_replaced_by_the_taxed_value(self):
        capped_harris_subject()
        PropertyRecord.objects.filter(account_number=HARRIS.key).update(assessed_value=None)

        subject = HARRIS.adapter.get_subject(HARRIS.key)

        self.assertEqual(subject.assessed_value, Decimal("275000.00"))
        self.assertIsNone(subject.market_value)
        self.assertEqual(subject.taxed_value, Decimal("275000.00"))

    def test_a_market_value_of_zero_is_missing_and_leaves_the_savings(self):
        """HCAD's market value is 0, so the report's value is the taxed one (#556)."""
        HARRIS.make_subject()
        PropertyRecord.objects.filter(account_number=HARRIS.key).update(
            assessed_value=Decimal("0"), value=Decimal("275000")
        )
        comps = comparables_at(100, 100, 100)

        subject = HARRIS.adapter.get_subject(HARRIS.key)
        page = get(self.client, HARRIS, REPORT, HARRIS.key, comps)

        self.assertEqual(subject.assessed_value, Decimal("275000.00"))
        self.assertEqual(subject.market_value, Decimal("0.00"))
        self.assertEqual(page.context["equity"].estimated_savings, 75000.0)
        self.assert_every_surface_states(HARRIS, comps, MISSING)


class HarrisIdenticalComparablesTests(TestCase):
    def test_comparables_identical_to_the_subject_do_not_support_a_reduction(self):
        """The median of $150,000 homes of 900 sqft is a fraction of a cent below $150,000."""
        for number in range(5):
            key = f"TWIN{number}"
            prop = PropertyRecord.objects.create(
                account_number=key,
                is_residential=True,
                is_data_ready=True,
                street_number=str(number),
                street_name="Twin St",
                zipcode="77001",
                latitude=Decimal("29.8"),
                longitude=Decimal("-95.5"),
                assessed_value=Decimal("150000"),
                value=Decimal("140000"),
                building_area=900,
            )
            BuildingDetail.objects.create(
                property=prop,
                account_number=key,
                building_number=1,
                heat_area=900,
                bedrooms=2,
                bathrooms=1,
                year_built=1960,
                quality_code="C",
                is_active=True,
            )

        response = self.client.get("/protest/TWIN0/")

        self.assertEqual(response.context["comparable_count"], 4)
        self.assertLess(response.context["equity"].median_assessed_value, Decimal("150000"))
        self.assertEqual(page_explanation(response), ALREADY_BELOW)


def harris_unit(
    code: str, base: str | None, *, whole: str | None = None, levies: bool = True
) -> None:
    """One 2026 taxing unit on SHARED001, at 1% when it ``levies``.

    ``base`` is the unit's part of the property and ``whole`` the whole property's value.
    """
    if levies:
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code=code, adopted_rate=Decimal("0.01")
        )
    PropertyJurisdictionExemption.objects.create(
        county="harris",
        account_number=HARRIS.key,
        tax_year=2026,
        tax_unit_code=code,
        taxable_value=base,
        assessed_value=whole,
    )


def harris_units(*bases: str) -> None:
    """One 2026 taxing unit per base, all at the same rate, on SHARED001."""
    for number, base in enumerate(bases):
        harris_unit(f"U{number}", base)


class HarrisUnitsWithDifferentBasesTests(SurfaceTestCase):
    """Tax rows that hold another value than the property record, for one unit or for all (#332).

    When all of them do, the tax totals are withheld (#336), so no unit is left to name.
    """

    #: Medians of $290,000 and $480,000 for the 2,000 sqft subject.
    MEDIAN_290K = comparables_at(145, 145, 145)
    MEDIAN_480K = comparables_at(240, 240, 240)

    def test_a_unit_on_a_higher_base_is_named_although_total_savings_are_zero(self):
        capped_harris_subject("300000")
        harris_units("300000", "500000")

        page = get(self.client, HARRIS, REPORT, HARRIS.key, MEDIAN_400K)

        self.assertTrue(page.context["tax_impact"].may_show_totals)
        self.assertEqual(page.context["tax_impact"].estimated_savings, Decimal("0.00"))
        self.assert_every_surface_states(HARRIS, MEDIAN_400K, UNITS_DIFFER)

    def test_every_unit_on_a_higher_base_leaves_the_cap_text(self):
        capped_harris_subject("275000")
        harris_units("300000", "300000")

        self.assert_every_surface_states(HARRIS, self.MEDIAN_290K, BLOCKED)

    def test_one_unit_on_the_property_record_value_and_one_higher(self):
        capped_harris_subject("275000")
        harris_units("275000", "300000")

        self.assert_every_surface_states(HARRIS, self.MEDIAN_290K, UNITS_DIFFER)

    def test_every_unit_below_the_median_says_nothing_of_savings_on_an_uncapped_home(self):
        capped_harris_subject("500000", cap="N")
        harris_units("470000", "470000")

        self.assert_every_surface_states(HARRIS, self.MEDIAN_480K, DIRECT)

    def test_some_units_below_the_median_can_leave_no_saving_on_an_uncapped_home(self):
        """The unit on the published value falls, and the two others rise by more."""
        capped_harris_subject("500000", cap="N")
        harris_units("500000", "460000", "460000")

        self.assert_every_surface_states(HARRIS, self.MEDIAN_480K, f"{DIRECT} {NO_TAX_SAVING_NOTE}")


class BcadTests(SurfaceTestCase):
    """The data of Brazos and Brazoria never says which cap applied, so neither does the text."""

    COUNTIES = (BRAZOS, BRAZORIA)

    #: At and above the subject's $300,000 assessed value for 2,000 sqft.
    MEDIANS = (150, 160)

    def setUp(self):
        for county in self.COUNTIES:
            county.make_subject()

    def _history(self, cap_account: str) -> None:
        for county in self.COUNTIES:
            AssessmentHistory.objects.create(
                county=county.slug,
                account_number=county.key,
                tax_year=2025,
                assessed_value=Decimal("300000"),
                appraised_value=Decimal("340000"),
                market_value=Decimal("340000"),
                cap_account=cap_account,
            )

    def _assert_states(self, text: str) -> None:
        for county in self.COUNTIES:
            for median in self.MEDIANS:
                with self.subTest(median=median):
                    self.assert_every_surface_states(county, comparables_at(*[median] * 3), text)
        for name in ("10%", "20%", "homestead", "circuit breaker", "circuit-breaker"):
            self.assertNotIn(name, text.lower())

    def test_without_a_history_row(self):
        self._assert_states(NOT_BELOW_TAXED_VALUE)

    def test_with_a_history_row_that_reports_no_cap(self):
        self._history("")

        self._assert_states(NOT_BELOW_TAXED_VALUE)

    def test_with_a_history_row_that_reports_a_cap(self):
        self._history("Y")

        self._assert_states(f"{NOT_BELOW_TAXED_VALUE} {COUNTY_CAP_NOTE}")


class NoComparablesTests(TestCase):
    def test_the_notice_only_row_keeps_its_shortfall_column_and_leaves_the_explanation_blank(self):
        for county in (HARRIS, BRAZOS, BRAZORIA):
            county.make_subject()
            with self.subTest(county=county.slug):
                response = get(self.client, county, CSV, county.key, [])
                (row,) = csv.DictReader(io.StringIO(response.content.decode()))

                self.assertEqual(row["cap_explanation"], "")
                self.assertIn("no comparables meet", row["comparable_shortfall"])
                self.assertEqual(
                    {column for column, cell in row.items() if cell}, {"comparable_shortfall"}
                )


class BannerWordingTests(SimpleTestCase):
    TEMPLATES = Path(__file__).resolve().parents[3] / "templates"

    def test_no_template_calls_a_value_reduction_savings(self):
        sources = {
            path.name: path.read_text(encoding="utf-8") for path in self.TEMPLATES.rglob("*.html")
        }

        self.assertEqual(
            [name for name, source in sources.items() if "equity protest savings" in source], []
        )
        self.assertIn(
            "Estimated value reduction at the comparable median:", sources["protest_analysis.html"]
        )
