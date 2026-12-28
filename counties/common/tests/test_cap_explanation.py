"""The cap explanation: which case a report states, and its text (#293).

That every surface prints it is tested in ``test_cap_explanation_surfaces.py``.
The sentences are written out here as literals from the ticket, not read back from the code
under test.
"""

from __future__ import annotations

import textwrap
from decimal import Decimal
from typing import Any

from django.test import SimpleTestCase

from counties.common.cap_explanation import CapCase, CapExplanation, explain_cap
from counties.common.contracts import ValueBasis
from counties.common.exports import PDF_NOTICE_WIDTH
from counties.common.tax_impact import TaxImpactResult

MISSING = (
    "A win cannot be related to the taxable value for this year, because the property record "
    "has no market or taxed value."
)
NO_TARGET = (
    "A win cannot be related to the taxable value for this year, because the comparables give "
    "no median value."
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
NOT_BELOW_TAXED_VALUE = (
    "The comparable median is not below the value this property is already taxed on, so a win "
    "at that median would not lower the taxable value for this year."
)
CAP_NOT_KNOWN = (
    "This property is already taxed on a value below market. A win at the comparable median "
    "would not lower the taxable value for this year."
)
CAP_HOLDS = (
    "A cap already holds the taxed value below market, so a win at the comparable median would "
    "not lower the taxable value for this year."
)
COSMETIC = (
    f"{CAP_HOLDS} It is not expected to change it next year either, because the median is not "
    "below the most the cap allows. New improvements can raise that limit."
)
BLOCKED = f"{CAP_HOLDS} It may limit the increase next year."
BLOCKED_CAP_ENDS_2026 = (
    f"{CAP_HOLDS} It may matter next year, because the 20% cap ends after 2026 under current law."
)

COUNTY_CAP_NOTE = "County records show that a value cap lowered that value."
NOT_BELOW_TAXED_VALUE_CAPPED = f"{NOT_BELOW_TAXED_VALUE} {COUNTY_CAP_NOTE}"
NO_TAX_SAVING_NOTE = (
    "Exemptions, rounding or a different value in the tax records leave no estimated tax saving."
)
MEDIAN_TAX_NOTE = (
    "The tax shown at the median ignores this, so the bill would stay at the current amount."
)
#: Cosmetic has room for this shorter sentence only: the full one would make a fifth PDF line.
SHORT_MEDIAN_TAX_NOTE = "The median tax shown ignores it."

CENT = Decimal("0.01")


def tax_impact(
    completeness: str = "missing",
    *,
    current_tax: str = "0",
    median_tax: str = "0",
    savings: str = "0",
    units: tuple[tuple[str | None, str | None], ...] = (),
) -> TaxImpactResult:
    """A tax impact holding only what the explanation reads."""

    def money(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    return TaxImpactResult(
        tax_year=2026,
        current_tax_owed=Decimal(current_tax),
        median_tax_owed=Decimal(median_tax),
        estimated_savings=Decimal(savings),
        effective_rate=Decimal("0"),
        current_assessed_value=None,
        taxable_value_used=None,
        completeness=completeness,
        warnings=[],
        exemptions_summary=[],
        per_unit_breakdown=[
            {"current_taxable_value": money(current), "median_taxable_value": money(median)}
            for current, median in units
        ],
    )


#: Complete totals where the median scenario costs more than today, as a held value gives.
TAX_RISES = tax_impact("complete", current_tax="6000", median_tax="8000")


def history_row(
    year: int = 2026,
    *,
    percent: int = 10,
    appraised: str = "275000",
    reported: bool = True,
    **cap_status: Any,
) -> dict[str, Any]:
    """An assessment-history row as ``evaluate_assessment_history`` returns it."""
    return {
        "tax_year": year,
        "appraised_value": Decimal(appraised),
        "cap_reported": reported,
        "cap_status": {
            "status": "within_limit",
            "cap_type": "homestead" if percent == 10 else "circuit_breaker",
            "limit_percent": Decimal(percent),
            **cap_status,
        },
    }


def market_basis(**overrides: Any) -> CapExplanation:
    """Explain a home taxed on 275,000 with a 500,000 market value and a median of 400,000."""
    arguments: dict[str, Any] = {
        "target": Decimal("400000"),
        "taxed_value": Decimal("275000"),
        "market_value": Decimal("500000"),
        "value_basis": ValueBasis.MARKET,
        "tax_year": 2026,
        "history": [history_row()],
        "tax_impact": tax_impact(),
    }
    return explain_cap(**{**arguments, **overrides})


def capped_basis(**overrides: Any) -> CapExplanation:
    """The same home in a county whose comparables are already on capped values."""
    return market_basis(**{"market_value": None, "value_basis": ValueBasis.CAPPED, **overrides})


class CapExplanationTestCase(SimpleTestCase):
    def assert_explains(self, explanation: CapExplanation, case: CapCase, text: str) -> None:
        self.assertEqual((explanation.case, explanation.text), (case, text))


class UnrelatableTests(CapExplanationTestCase):
    def test_no_taxed_value_is_missing_on_either_basis(self):
        self.assert_explains(market_basis(taxed_value=None), CapCase.MISSING, MISSING)
        self.assert_explains(capped_basis(taxed_value=None), CapCase.MISSING, MISSING)

    def test_no_market_value_is_missing_only_when_the_target_is_on_a_market_basis(self):
        self.assert_explains(market_basis(market_value=None), CapCase.MISSING, MISSING)
        self.assertNotEqual(capped_basis(market_value=None).case, CapCase.MISSING)

    def test_a_market_value_of_zero_is_missing_when_the_target_is_on_a_market_basis(self):
        for target in (Decimal("400000"), None):
            with self.subTest(target=target):
                self.assert_explains(
                    market_basis(market_value=Decimal("0.00"), target=target),
                    CapCase.MISSING,
                    MISSING,
                )

    def test_a_market_value_of_zero_changes_nothing_on_a_capped_basis(self):
        for target, case in (
            (Decimal("400000"), CapCase.NOT_BELOW_TAXED_VALUE),
            (Decimal("200000"), CapCase.DIRECT),
            (None, CapCase.NO_TARGET),
        ):
            with self.subTest(target=target):
                explanation = capped_basis(market_value=Decimal("0.00"), target=target)

                self.assertEqual(explanation.case, case)
                self.assertEqual(explanation, capped_basis(market_value=None, target=target))

    def test_missing_comes_before_no_target(self):
        self.assertEqual(market_basis(taxed_value=None, target=None).case, CapCase.MISSING)

    def test_no_comparable_median_is_no_target(self):
        self.assert_explains(market_basis(target=None), CapCase.NO_TARGET, NO_TARGET)
        self.assert_explains(capped_basis(target=None), CapCase.NO_TARGET, NO_TARGET)


class ValueBoundaryTests(CapExplanationTestCase):
    """Targets one cent below, equal to and one cent above each value they are compared with."""

    def test_market_value(self):
        market = Decimal("300000.00")
        for target, case in (
            (market - CENT, CapCase.COSMETIC),
            (market, CapCase.ALREADY_BELOW),
            (market + CENT, CapCase.ALREADY_BELOW),
        ):
            with self.subTest(target=target):
                # The ceiling is 275,000, so a target below market is above the ceiling.
                explanation = market_basis(
                    target=target,
                    market_value=market,
                    taxed_value=Decimal("250000"),
                    history=[history_row(appraised="250000")],
                )

                self.assertEqual(explanation.case, case)

        self.assert_explains(
            market_basis(target=Decimal("500000")), CapCase.ALREADY_BELOW, ALREADY_BELOW
        )

    def test_a_target_a_fraction_of_a_cent_below_market_value_is_equal_to_it(self):
        explanation = market_basis(
            target=Decimal("149999.99999999999"),
            market_value=Decimal("150000.00"),
            taxed_value=Decimal("150000.00"),
        )

        self.assertEqual(explanation.case, CapCase.ALREADY_BELOW)

    def test_taxed_value(self):
        taxed = Decimal("275000.00")
        for target, on_market, on_capped in (
            (taxed - CENT, CapCase.DIRECT, CapCase.DIRECT),
            (taxed, CapCase.BLOCKED, CapCase.NOT_BELOW_TAXED_VALUE),
            (taxed + CENT, CapCase.BLOCKED, CapCase.NOT_BELOW_TAXED_VALUE),
        ):
            with self.subTest(target=target):
                self.assertEqual(market_basis(target=target).case, on_market)
                self.assertEqual(capped_basis(target=target).case, on_capped)

    def test_next_years_ceiling(self):
        ceiling = Decimal("302500.00")
        for target, case, text in (
            (ceiling - CENT, CapCase.BLOCKED, BLOCKED),
            (ceiling, CapCase.COSMETIC, COSMETIC),
            (ceiling + CENT, CapCase.COSMETIC, COSMETIC),
        ):
            with self.subTest(target=target):
                self.assert_explains(market_basis(target=target), case, text)

    def test_the_ceiling_is_rounded_to_the_cent(self):
        # 10% above 275,000.05 is 302,500.055, which rounds to 302,500.06.
        row = history_row(appraised="275000.05")
        for target, case in (("302500.05", CapCase.BLOCKED), ("302500.06", CapCase.COSMETIC)):
            with self.subTest(target=target):
                explanation = market_basis(
                    target=Decimal(target), taxed_value=Decimal("275000.05"), history=[row]
                )

                self.assertEqual(explanation.case, case)


class CappedBasisTests(CapExplanationTestCase):
    def test_the_target_is_never_compared_with_market_value(self):
        explanation = capped_basis(market_value=Decimal("300000"))

        self.assert_explains(
            explanation, CapCase.NOT_BELOW_TAXED_VALUE, NOT_BELOW_TAXED_VALUE_CAPPED
        )

    def test_the_county_cap_is_mentioned_only_when_the_report_year_row_reports_one(self):
        for history, text in (
            ([history_row()], NOT_BELOW_TAXED_VALUE_CAPPED),
            ([history_row(reported=False)], NOT_BELOW_TAXED_VALUE),
            ([history_row(2025)], NOT_BELOW_TAXED_VALUE),
            ([{"tax_year": 2026, "coverage_status": "not_yet_assessed"}], NOT_BELOW_TAXED_VALUE),
            ([], NOT_BELOW_TAXED_VALUE),
        ):
            with self.subTest(history=history):
                self.assert_explains(
                    capped_basis(history=history), CapCase.NOT_BELOW_TAXED_VALUE, text
                )


class KnownCapTests(CapExplanationTestCase):
    def test_a_cap_that_is_not_known_is_not_named(self):
        for reason, history in (
            ("no history", []),
            ("no row for the report year", [history_row(2025)]),
            ("no cap reported", [history_row(reported=False)]),
            ("another appraised value", [history_row(appraised="275000.01")]),
            ("no appraised value", [{**history_row(), "appraised_value": None}]),
            ("over the limit", [history_row(status="over_limit")]),
            ("no cap identified", [history_row(status="unknown", limit_percent=None)]),
            ("no limit", [history_row(limit_percent=None)]),
            ("no cap status", [{**history_row(), "cap_status": None}]),
            ("only a year and a value", [{"tax_year": 2026, "assessed_value": 275000}]),
        ):
            with self.subTest(reason):
                self.assert_explains(
                    market_basis(history=history), CapCase.CAP_NOT_KNOWN, CAP_NOT_KNOWN
                )

    def test_the_newest_history_year_stands_in_for_a_missing_tax_year(self):
        history = [history_row(2024, reported=False), history_row(2025)]

        self.assertEqual(market_basis(tax_year=None, history=history).case, CapCase.COSMETIC)
        self.assertEqual(
            market_basis(tax_year=None, history=[*history, history_row(2026, reported=False)]).case,
            CapCase.CAP_NOT_KNOWN,
        )

    def test_the_twenty_percent_cap_sets_a_ceiling_only_while_it_is_in_force_next_year(self):
        # The ceiling would be 20% above 275,000, which is 330,000.
        for year, target, case, text in (
            (2025, "329999.99", CapCase.BLOCKED, BLOCKED),
            (2025, "330000", CapCase.COSMETIC, COSMETIC),
            (2026, "329999.99", CapCase.BLOCKED, BLOCKED_CAP_ENDS_2026),
            (2026, "400000", CapCase.BLOCKED, BLOCKED_CAP_ENDS_2026),
        ):
            with self.subTest(year=year, target=target):
                explanation = market_basis(
                    target=Decimal(target),
                    tax_year=year,
                    history=[history_row(year, percent=20)],
                )

                self.assert_explains(explanation, case, text)


class TaxFigureTests(CapExplanationTestCase):
    """The explanation stays consistent with the tax figures printed beside it."""

    def test_a_unit_that_falls_is_named_whether_or_not_totals_are_complete(self):
        units = (("300000", "400000"), (None, None), ("500000", None), ("500000", "499999.99"))
        for completeness in ("complete", "partial"):
            for explain in (market_basis, capped_basis):
                with self.subTest(completeness=completeness, basis=explain.__name__):
                    self.assert_explains(
                        explain(tax_impact=tax_impact(completeness, units=units)),
                        CapCase.UNITS_DIFFER,
                        UNITS_DIFFER,
                    )

    def test_units_that_do_not_fall_or_lack_a_value_are_skipped(self):
        units = (("300000", "300000"), ("300000", "400000"), (None, "1"), ("500000", None))

        self.assertEqual(
            market_basis(tax_impact=tax_impact("partial", units=units)).case, CapCase.COSMETIC
        )

    def test_direct_and_already_below_come_before_units_that_differ(self):
        falls = tax_impact("complete", savings="10", units=(("500000", "200000"),))

        self.assertEqual(
            market_basis(target=Decimal("200000"), tax_impact=falls).case, CapCase.DIRECT
        )
        self.assertEqual(
            market_basis(target=Decimal("500000"), tax_impact=falls).case, CapCase.ALREADY_BELOW
        )

    def test_direct_accounts_for_complete_totals_with_no_savings(self):
        for impact, text in (
            (tax_impact("complete", savings="0.00"), f"{DIRECT} {NO_TAX_SAVING_NOTE}"),
            (tax_impact("complete", savings="0.01"), DIRECT),
            (tax_impact("partial", savings="0.00"), DIRECT),
            (tax_impact("missing", savings="0.00"), DIRECT),
        ):
            for explain in (market_basis, capped_basis):
                with self.subTest(completeness=impact.completeness, basis=explain.__name__):
                    self.assert_explains(
                        explain(target=Decimal("200000"), tax_impact=impact), CapCase.DIRECT, text
                    )

    def test_a_higher_median_tax_is_explained_only_beside_complete_totals(self):
        held = {
            CapCase.NOT_BELOW_TAXED_VALUE: (
                lambda impact: capped_basis(tax_impact=impact),
                NOT_BELOW_TAXED_VALUE_CAPPED,
                MEDIAN_TAX_NOTE,
            ),
            CapCase.CAP_NOT_KNOWN: (
                lambda impact: market_basis(history=[], tax_impact=impact),
                CAP_NOT_KNOWN,
                MEDIAN_TAX_NOTE,
            ),
            CapCase.COSMETIC: (
                lambda impact: market_basis(tax_impact=impact),
                COSMETIC,
                SHORT_MEDIAN_TAX_NOTE,
            ),
            CapCase.BLOCKED: (
                lambda impact: market_basis(target=Decimal("300000"), tax_impact=impact),
                BLOCKED,
                MEDIAN_TAX_NOTE,
            ),
        }
        for case, (explain, text, note) in held.items():
            with self.subTest(case=case):
                self.assert_explains(explain(TAX_RISES), case, f"{text} {note}")
                equal = tax_impact("complete", current_tax="6000", median_tax="6000")
                self.assert_explains(explain(equal), case, text)
                partial = tax_impact("partial", current_tax="6000", median_tax="8000")
                self.assert_explains(explain(partial), case, text)


class LengthTests(CapExplanationTestCase):
    def test_the_longest_version_of_every_text_fits_four_pdf_lines_in_plain_characters(self):
        no_savings = tax_impact("complete")
        falls = tax_impact("complete", units=(("500000", "400000"),))
        longest = [
            market_basis(taxed_value=None),
            market_basis(target=None),
            market_basis(target=Decimal("500000")),
            market_basis(target=Decimal("200000"), tax_impact=no_savings),
            market_basis(tax_impact=falls),
            capped_basis(tax_impact=TAX_RISES),
            market_basis(history=[], tax_impact=TAX_RISES),
            market_basis(tax_impact=TAX_RISES),
            market_basis(target=Decimal("300000"), tax_impact=TAX_RISES),
            market_basis(history=[history_row(percent=20)], tax_impact=TAX_RISES),
        ]

        self.assertEqual({explanation.case for explanation in longest}, set(CapCase))
        for explanation in longest:
            with self.subTest(text=explanation.text):
                self.assertLessEqual(len(textwrap.wrap(explanation.text, PDF_NOTICE_WIDTH)), 4)
                self.assertTrue(explanation.text.isascii())
                self.assertNotIn("'", explanation.text)
