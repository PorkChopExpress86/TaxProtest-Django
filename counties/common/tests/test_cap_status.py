"""evaluate_cap_status: county-neutral math over a per-county flag vocabulary.

Harris rows carry the Harris cap flag, HCAD's own Y/N/Pending Cap_acct: it says
whether a cap holds the year's value down, and the value says which cap. Brazos
rows carry a *derived* flag (see import_brazos_assessment_history's docstring)
that no cap is chosen from. These tests pin that the two are read differently.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.test import SimpleTestCase, TestCase

from counties.common.cap_status import evaluate_cap_status
from counties.common.tax_models import AssessmentHistory


def harris_status(
    flag: str,
    appraised: str | None,
    *,
    tax_year: int = 2026,
    prior: str | None = "300000",
    new_construction: str | None = "0",
    assessed: str | None = None,
    market: str | None = "99000000",
    prior_row: AssessmentHistory | None = None,
) -> dict[str, Any]:
    """Evaluate one Harris row, with no prior-year row to fall back to unless one is given."""

    def money(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    return evaluate_cap_status(
        AssessmentHistory(
            county="harris",
            account_number="CAPROW",
            tax_year=tax_year,
            assessed_value=money(assessed),
            appraised_value=money(appraised),
            market_value=money(market),
            prior_appraised_value=money(prior),
            new_construction_value=money(new_construction),
            cap_account=flag,
        ),
        prior_row,
    )


class HarrisCapResultAssertions(SimpleTestCase):
    """The complete results a Harris row can have, as the report reads them."""

    def assert_within(self, status: dict[str, Any], cap_type: str, percent: str) -> None:
        self.assertEqual(status["cap_type"], cap_type)
        self.assertEqual(status["limit_percent"], Decimal(percent))
        self.assertEqual(status["status"], "within_limit")
        self.assertEqual(status["label"], "Within cap")

    def assert_no_limit(self, status: dict[str, Any], cap_type: str, code: str, label: str) -> None:
        self.assertEqual(status["cap_type"], cap_type)
        self.assertEqual(status["status"], code)
        self.assertEqual(status["label"], label)
        self.assertIsNone(status["limit_percent"])
        self.assertIsNone(status["allowed_value"])
        self.assertIsNone(status["overage"])

    def assert_needs_review(self, status: dict[str, Any]) -> None:
        self.assert_no_limit(status, "unknown", "unknown", "Needs review")

    def assert_no_cap_applied(self, status: dict[str, Any]) -> None:
        self.assert_no_limit(status, "none", "not_applicable", "No cap applied")


class FlaggedRowCapChoiceTests(HarrisCapResultAssertions):
    """While both caps exist, a flagged row's cap is the one whose limit it sits on."""

    CIRCUIT_BREAKER_YEARS = (2024, 2025, 2026)

    def test_a_value_on_the_twenty_percent_limit_is_the_circuit_breaker(self):
        for tax_year in self.CIRCUIT_BREAKER_YEARS:
            with self.subTest(tax_year=tax_year):
                status = harris_status("Y", "360000", tax_year=tax_year)
                self.assert_within(status, "circuit_breaker", "20")
                self.assertEqual(status["allowed_value"], Decimal("360000.00"))
                self.assertEqual(status["increase_percent"], Decimal("20.00"))
            with self.subTest(tax_year=tax_year, new_construction=10000):
                self.assert_within(
                    harris_status("Y", "370000", tax_year=tax_year, new_construction="10000"),
                    "circuit_breaker",
                    "20",
                )

    def test_a_value_on_the_ten_percent_limit_is_the_homestead_cap(self):
        for tax_year in self.CIRCUIT_BREAKER_YEARS:
            with self.subTest(tax_year=tax_year):
                self.assert_within(
                    harris_status("Y", "330000", tax_year=tax_year), "homestead", "10"
                )
            with self.subTest(tax_year=tax_year, new_construction=10000):
                self.assert_within(
                    harris_status("Y", "340000", tax_year=tax_year, new_construction="10000"),
                    "homestead",
                    "10",
                )

    def test_a_limit_rounded_down_to_a_whole_dollar_still_matches(self):
        # 20% above $300,009 is $360,010.80, and 10% above it is $330,009.90.
        self.assert_within(harris_status("Y", "360010", prior="300009"), "circuit_breaker", "20")
        self.assert_within(harris_status("Y", "330009", prior="300009"), "homestead", "10")

    def test_a_value_on_neither_limit_names_no_cap(self):
        for appraised in (
            "250000",
            "329999",
            "330001",
            "345000",
            "359999",
            "360001",
            "400000",
        ):
            with self.subTest(appraised=appraised):
                self.assert_needs_review(harris_status("Y", appraised))

    def test_a_value_on_both_limits_names_no_cap(self):
        # The limits on a $4 value are $4.40 and $4.80, and HCAD's rounding makes both $4.
        self.assert_needs_review(harris_status("Y", "4", prior="4"))

    def test_a_missing_value_names_no_cap(self):
        for prior in (None, "0"):
            with self.subTest(prior=prior):
                self.assert_needs_review(harris_status("Y", "360000", prior=prior))
        with self.subTest("only the assessed value"):
            status = harris_status("Y", None, assessed="360000")
            self.assert_needs_review(status)
            self.assertEqual(status["increase_percent"], Decimal("20.00"))

    def test_a_zero_prior_value_falls_back_to_the_prior_row(self):
        prior_row = AssessmentHistory(appraised_value=Decimal("300000"))
        self.assert_within(
            harris_status("Y", "360000", prior="0", prior_row=prior_row), "circuit_breaker", "20"
        )

    def test_a_missing_market_value_still_names_the_cap(self):
        self.assert_within(harris_status("Y", "360000", market=None), "circuit_breaker", "20")

    def test_the_circuit_breaker_is_named_at_any_value(self):
        # HCAD holds flagged property above 23.231's $5 million qualifying value at 20%.
        self.assert_within(
            harris_status("Y", "12000000", prior="10000000"), "circuit_breaker", "20"
        )


class FlaggedRowOutsideTheCircuitBreakerYearsTests(HarrisCapResultAssertions):
    """Before 2024 and after 2026 the same rule applies, with only the 10% limit to sit on."""

    OTHER_YEARS = (2022, 2023, 2027)

    def test_a_value_on_the_ten_percent_limit_is_the_homestead_cap(self):
        for tax_year in self.OTHER_YEARS:
            with self.subTest(tax_year=tax_year):
                self.assert_within(
                    harris_status("Y", "330000", tax_year=tax_year), "homestead", "10"
                )
            with self.subTest(tax_year=tax_year, new_construction=10000):
                self.assert_within(
                    harris_status("Y", "340000", tax_year=tax_year, new_construction="10000"),
                    "homestead",
                    "10",
                )
            with self.subTest(tax_year=tax_year, rounded_down=True):
                self.assert_within(
                    harris_status("Y", "330009", tax_year=tax_year, prior="300009"),
                    "homestead",
                    "10",
                )

    def test_a_value_anywhere_else_names_no_cap(self):
        # $360,000 is a 20% rise, but no 20% cap exists in these years.
        for tax_year in self.OTHER_YEARS:
            for appraised in ("250000", "315000", "329999", "330001", "360000", "400000"):
                with self.subTest(tax_year=tax_year, appraised=appraised):
                    self.assert_needs_review(harris_status("Y", appraised, tax_year=tax_year))

    def test_a_missing_value_names_no_cap(self):
        for tax_year in self.OTHER_YEARS:
            for prior in (None, "0"):
                with self.subTest(tax_year=tax_year, prior=prior):
                    self.assert_needs_review(
                        harris_status("Y", "330000", tax_year=tax_year, prior=prior)
                    )
            with self.subTest(tax_year=tax_year, only="the assessed value"):
                self.assert_needs_review(
                    harris_status("Y", None, tax_year=tax_year, assessed="330000")
                )

    def test_a_limit_made_only_of_new_construction_names_no_cap(self):
        # With a prior value of $0 every limit is the new construction itself, and only
        # one limit exists in these years, so the value would seem to sit on it.
        prior_row = AssessmentHistory(appraised_value=Decimal("0"))
        for tax_year in self.OTHER_YEARS:
            with self.subTest(tax_year=tax_year):
                self.assert_needs_review(
                    harris_status(
                        "Y",
                        "250000",
                        tax_year=tax_year,
                        prior=None,
                        new_construction="250000",
                        prior_row=prior_row,
                    )
                )


class FlaggedRowAboveMarketTests(HarrisCapResultAssertions):
    """A cap never lets a value exceed market, so a value on a limit can still be over."""

    def test_a_value_on_a_limit_but_above_market_is_over_the_cap(self):
        for tax_year, appraised, cap_type, percent in (
            (2022, "330000", "homestead", "10"),
            (2026, "330000", "homestead", "10"),
            (2026, "360000", "circuit_breaker", "20"),
            (2027, "330000", "homestead", "10"),
        ):
            with self.subTest(tax_year=tax_year, appraised=appraised):
                status = harris_status("Y", appraised, tax_year=tax_year, market="320000")
                self.assertEqual(status["cap_type"], cap_type)
                self.assertEqual(status["limit_percent"], Decimal(percent))
                self.assertEqual(status["status"], "over_limit")
                self.assertEqual(status["label"], "Over cap")
                self.assertEqual(status["allowed_value"], Decimal("320000.00"))
                self.assertEqual(status["overage"], Decimal(appraised) - Decimal("320000"))


class UnflaggedRowTests(HarrisCapResultAssertions):
    """A row whose flag is not "Y" is never measured against a limit."""

    def test_n_says_no_cap_was_applied(self):
        for tax_year in range(2022, 2028):
            for appraised in ("315000", "330000", "360000"):
                for market in (appraised, "500000"):
                    with self.subTest(tax_year=tax_year, appraised=appraised, market=market):
                        self.assert_no_cap_applied(
                            harris_status("N", appraised, tax_year=tax_year, market=market)
                        )

    def test_any_other_flag_needs_review(self):
        for flag in ("Pending", "", "0.0539"):
            for tax_year in (2022, 2026, 2027):
                with self.subTest(flag=flag, tax_year=tax_year):
                    self.assert_needs_review(harris_status(flag, "360000", tax_year=tax_year))
                with self.subTest(flag=flag, tax_year=tax_year, values="not set"):
                    self.assert_needs_review(
                        harris_status(flag, None, tax_year=tax_year, market=None)
                    )

    def test_flags_are_compared_without_case_or_surrounding_spaces(self):
        self.assert_no_cap_applied(harris_status(" n ", "360000"))
        self.assert_within(harris_status(" y ", "360000"), "circuit_breaker", "20")


class HarrisTypedFlagTests(TestCase):
    """The Harris cap flag is Y, N or Pending, never blank on real rows.

    The real 2022-2026 load is 5.5M "N", 2.3M "Y", 26k "Pending" -- so a
    non-emptiness test would treat every property as capped. These pin the
    flag's actual values, and the prior value a flagged row is measured from.
    """

    def _pair(self, flag: str, *, county: str = "harris", appraised: str = "470000"):
        prior = AssessmentHistory.objects.create(
            account_number=f"CAPFLAG{flag or 'BLANK'}{appraised}",
            tax_year=2025,
            county=county,
            assessed_value=Decimal("400000"),
            appraised_value=Decimal("400000"),
            market_value=Decimal("430000"),
        )
        current = AssessmentHistory.objects.create(
            account_number=f"CAPFLAG{flag or 'BLANK'}{appraised}",
            tax_year=2026,
            county=county,
            assessed_value=Decimal(appraised),
            appraised_value=Decimal(appraised),
            market_value=Decimal("600000"),
            prior_appraised_value=Decimal("400000"),
            new_construction_value=Decimal("0"),
            cap_account=flag,
        )
        return evaluate_cap_status(current, prior)

    def test_homestead_uses_ten_percent_plus_new_construction(self):
        prior = AssessmentHistory.objects.create(
            account_number="HIST003",
            tax_year=2025,
            assessed_value=Decimal("300000"),
            appraised_value=Decimal("300000"),
            market_value=Decimal("330000"),
        )
        current = AssessmentHistory.objects.create(
            account_number="HIST003",
            tax_year=2026,
            assessed_value=Decimal("340000"),
            appraised_value=Decimal("340000"),
            market_value=Decimal("380000"),
            prior_appraised_value=Decimal("300000"),
            new_construction_value=Decimal("10000"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "homestead")
        self.assertEqual(status["limit_percent"], Decimal("10"))
        self.assertEqual(status["allowed_value"], Decimal("340000.00"))
        self.assertEqual(status["status"], "within_limit")
        self.assertEqual(status["increase_percent"], Decimal("13.33"))

    def test_circuit_breaker_uses_twenty_percent(self):
        prior = AssessmentHistory.objects.create(
            account_number="HIST004",
            tax_year=2025,
            assessed_value=Decimal("400000"),
            appraised_value=Decimal("400000"),
            market_value=Decimal("430000"),
        )
        current = AssessmentHistory.objects.create(
            account_number="HIST004",
            tax_year=2026,
            assessed_value=Decimal("480000"),
            appraised_value=Decimal("480000"),
            market_value=Decimal("600000"),
            prior_appraised_value=Decimal("400000"),
            new_construction_value=Decimal("0"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "circuit_breaker")
        self.assertEqual(status["limit_percent"], Decimal("20"))
        self.assertEqual(status["allowed_value"], Decimal("480000.00"))
        self.assertEqual(status["status"], "within_limit")
        self.assertEqual(status["increase_percent"], Decimal("20.00"))

    def test_prior_value_falls_back_to_prior_row_appraised_value(self):
        # Tier 2: current.prior_appraised_value is missing (the county's own
        # export didn't carry a prior-year figure on this row), so
        # evaluate_cap_status must join the prior AssessmentHistory row and
        # read its appraised_value. prior.assessed_value is set to a
        # different number so a wrong (tier-3) read would produce a
        # different, wrong result below.
        prior = AssessmentHistory.objects.create(
            account_number="HIST005",
            tax_year=2025,
            assessed_value=Decimal("280000"),
            appraised_value=Decimal("300000"),
            market_value=Decimal("330000"),
        )
        current = AssessmentHistory.objects.create(
            account_number="HIST005",
            tax_year=2026,
            assessed_value=Decimal("340000"),
            appraised_value=Decimal("340000"),
            market_value=Decimal("380000"),
            prior_appraised_value=None,
            new_construction_value=Decimal("10000"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "homestead")
        # 300k (prior.appraised_value) +10% + 10k new construction = 340k.
        # Falling through to prior.assessed_value (280k) would give 318k,
        # and name no cap.
        self.assertEqual(status["allowed_value"], Decimal("340000.00"))
        self.assertEqual(status["status"], "within_limit")
        self.assertEqual(status["increase_percent"], Decimal("13.33"))

    def test_prior_value_falls_back_to_prior_row_assessed_value(self):
        # Tier 3: current.prior_appraised_value is missing AND the prior
        # row's own appraised_value is also missing (e.g. an incomplete
        # prior-year import) -- evaluate_cap_status must fall all the way
        # through to prior.assessed_value rather than treating the property
        # as having no prior value.
        prior = AssessmentHistory.objects.create(
            account_number="HIST006",
            tax_year=2025,
            assessed_value=Decimal("295000"),
            appraised_value=None,
            market_value=Decimal("330000"),
        )
        current = AssessmentHistory.objects.create(
            account_number="HIST006",
            tax_year=2026,
            assessed_value=Decimal("334500"),
            appraised_value=Decimal("334500"),
            market_value=Decimal("380000"),
            prior_appraised_value=None,
            new_construction_value=Decimal("10000"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "homestead")
        # 295k (prior.assessed_value) +10% + 10k new construction = 334.5k.
        self.assertEqual(status["allowed_value"], Decimal("334500.00"))
        self.assertEqual(status["status"], "within_limit")
        self.assertEqual(status["increase_percent"], Decimal("13.39"))

    def test_y_means_a_cap_was_applied_and_the_value_says_which(self):
        at_ten = self._pair("Y", appraised="440000")
        self.assertEqual(at_ten["cap_type"], "homestead")
        self.assertEqual(at_ten["limit_percent"], Decimal("10"))

        at_twenty = self._pair("Y", appraised="480000")
        self.assertEqual(at_twenty["cap_type"], "circuit_breaker")
        self.assertEqual(at_twenty["limit_percent"], Decimal("20"))

        # A 17.5% rise sits on neither limit.
        between = self._pair("Y", appraised="470000")
        self.assertEqual(between["cap_type"], "unknown")
        self.assertIsNone(between["limit_percent"])

    def test_n_means_no_cap_was_applied(self):
        status = self._pair("N")
        self.assertEqual(status["cap_type"], "none")
        self.assertIsNone(status["limit_percent"])
        self.assertEqual(status["status"], "not_applicable")
        self.assertEqual(status["label"], "No cap applied")

    def test_pending_names_no_cap(self):
        status = self._pair("Pending")
        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])

    def test_flag_comparison_is_case_insensitive(self):
        self.assertEqual(self._pair("y", appraised="440000")["cap_type"], "homestead")

    def test_unexpected_values_name_no_cap(self):
        # A handful of real rows carry stray numerics from a misaligned column.
        self.assertEqual(self._pair("0.0539")["cap_type"], "unknown")

    def test_missing_appraised_value_does_not_use_assessed_value_to_choose_a_cap(self):
        prior = AssessmentHistory.objects.create(
            county="harris",
            account_number="CAPNOAPPRAISED",
            tax_year=2024,
            assessed_value=Decimal("4000000"),
            appraised_value=Decimal("4000000"),
            market_value=Decimal("4000000"),
        )
        current = AssessmentHistory.objects.create(
            county="harris",
            account_number="CAPNOAPPRAISED",
            tax_year=2025,
            assessed_value=Decimal("4800000"),
            appraised_value=None,
            market_value=Decimal("6000000"),
            prior_appraised_value=Decimal("4000000"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])
        self.assertEqual(status["increase_percent"], Decimal("20.00"))

    def test_homestead_cap_has_no_value_ceiling(self):
        # 23.23 caps a residence homestead regardless of value.
        prior = AssessmentHistory.objects.create(
            county="harris",
            account_number="HSNOCEIL",
            tax_year=2024,
            assessed_value=Decimal("8000000"),
            appraised_value=Decimal("8000000"),
            market_value=Decimal("8000000"),
        )
        current = AssessmentHistory.objects.create(
            county="harris",
            account_number="HSNOCEIL",
            tax_year=2025,
            assessed_value=Decimal("8800000"),
            appraised_value=Decimal("8800000"),
            market_value=Decimal("9900000"),
            prior_appraised_value=Decimal("8000000"),
            new_construction_value=Decimal("0"),
            cap_account="Y",
        )

        status = evaluate_cap_status(current, prior)

        self.assertEqual(status["cap_type"], "homestead")
        self.assertEqual(status["limit_percent"], Decimal("10"))
        self.assertEqual(status["allowed_value"], Decimal("8800000.00"))
        self.assertEqual(status["status"], "within_limit")


class NonTypedCountyFlagTests(TestCase):
    """Brazos's cap_account is derived (appraised > assessed), not HCAD's flag.

    evaluate_cap_status must not read Brazos's "Y" as "homestead cap" -- it
    doesn't know that, and asserting a 10%/20% limit it can't back up would
    put a fabricated number in front of the ARB. Confirms the county branch
    added alongside issue #14's flag-hardwiring finding.
    """

    def _pair(self, flag: str):
        prior = AssessmentHistory.objects.create(
            account_number=f"BCAPFLAG{flag or 'BLANK'}",
            tax_year=2025,
            county="brazos",
            assessed_value=Decimal("400000"),
            appraised_value=Decimal("400000"),
            market_value=Decimal("430000"),
        )
        current = AssessmentHistory.objects.create(
            account_number=f"BCAPFLAG{flag or 'BLANK'}",
            tax_year=2026,
            county="brazos",
            assessed_value=Decimal("470000"),
            appraised_value=Decimal("470000"),
            market_value=Decimal("600000"),
            prior_appraised_value=Decimal("400000"),
            new_construction_value=Decimal("0"),
            cap_account=flag,
        )
        return evaluate_cap_status(current, prior)

    def test_derived_y_flag_does_not_assert_homestead(self):
        status = self._pair("Y")
        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])
        self.assertEqual(status["status"], "unknown")
        self.assertEqual(status["label"], "Needs review")

    def test_derived_blank_flag_also_stays_unknown(self):
        # Absence of a cap reduction this year still isn't evidence of WHICH
        # cap regime the property is under -- stay honest either way.
        status = self._pair("")
        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])
        self.assertEqual(status["status"], "unknown")

    def test_year_over_year_increase_percent_is_still_real_data(self):
        # The one thing we DO know for any county: the raw value trend. Don't
        # let an unknown cap type hide a computable, county-neutral figure.
        status = self._pair("Y")
        self.assertEqual(status["increase_percent"], Decimal("17.50"))

    def test_no_allowed_value_or_overage_is_asserted(self):
        status = self._pair("Y")
        self.assertIsNone(status["allowed_value"])
        self.assertIsNone(status["overage"])

    def test_a_value_on_a_texas_limit_still_names_no_cap(self):
        # The Harris rule would name a cap for each of these rows, or say none was applied.
        for flag, appraised in (("Y", "440000"), ("Y", "480000"), ("N", "480000")):
            with self.subTest(flag=flag, appraised=appraised):
                status = evaluate_cap_status(
                    AssessmentHistory(
                        county="brazos",
                        tax_year=2026,
                        appraised_value=Decimal(appraised),
                        prior_appraised_value=Decimal("400000"),
                        cap_account=flag,
                    )
                )
                self.assertEqual(status["cap_type"], "unknown")
                self.assertEqual(status["label"], "Needs review")
                self.assertIsNone(status["limit_percent"])


class CircuitBreakerTaxYearTests(TestCase):
    """Tax Code 23.231 has a life, not just a rule.

    Added by Acts 2023, 88th Leg., 2nd C.S., Ch. 1 (S.B. 2) effective
    January 1, 2024 and expiring December 31, 2026, so the 20% limit is in
    force only for tax years 2024 through 2026. Harris history covers
    2022-2026, so a year-blind selection would judge the pre-2024 rows
    against a rule that postdates them.
    """

    def _pair(self, tax_year: int, *, flag: str = "N", appraised: str = "470000"):
        account = f"CBYEAR{tax_year}{flag}"
        prior = AssessmentHistory.objects.create(
            county="harris",
            account_number=account,
            tax_year=tax_year - 1,
            assessed_value=Decimal("400000"),
            appraised_value=Decimal("400000"),
            market_value=Decimal("430000"),
        )
        current = AssessmentHistory.objects.create(
            county="harris",
            account_number=account,
            tax_year=tax_year,
            assessed_value=Decimal(appraised),
            appraised_value=Decimal(appraised),
            market_value=Decimal("600000"),
            prior_appraised_value=Decimal("400000"),
            new_construction_value=Decimal("0"),
            cap_account=flag,
        )
        return evaluate_cap_status(current, prior)

    def test_2022_unflagged_row_had_no_cap_applied(self):
        status = self._pair(2022)
        self.assertEqual(status["cap_type"], "none")
        self.assertIsNone(status["limit_percent"])
        self.assertEqual(status["status"], "not_applicable")
        self.assertEqual(status["label"], "No cap applied")
        self.assertIsNone(status["allowed_value"])
        self.assertIsNone(status["overage"])

    def test_2023_is_still_before_the_first_applicable_tax_year(self):
        # S.B. 2 passed in 2023, but 23.231 took effect January 1, 2024:
        # enactment year and first applicable tax year are not the same.
        status = self._pair(2023, flag="Y", appraised="480000")
        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])

    def test_2024_is_the_first_applicable_tax_year(self):
        status = self._pair(2024, flag="Y", appraised="480000")
        self.assertEqual(status["cap_type"], "circuit_breaker")
        self.assertEqual(status["limit_percent"], Decimal("20"))
        # 400k +20% = 480k.
        self.assertEqual(status["status"], "within_limit")

    def test_2026_is_the_final_applicable_tax_year(self):
        status = self._pair(2026, flag="Y", appraised="480000")
        self.assertEqual(status["cap_type"], "circuit_breaker")
        self.assertEqual(status["limit_percent"], Decimal("20"))

    def test_2027_is_after_the_section_expires(self):
        # 23.231(k): "This section expires December 31, 2026."
        status = self._pair(2027, flag="Y", appraised="480000")
        self.assertEqual(status["cap_type"], "unknown")
        self.assertIsNone(status["limit_percent"])

    def test_year_over_year_increase_percent_survives_when_no_cap_applied(self):
        # No cap applied is not the same as no data: the value trend is
        # the whole point of the history table.
        self.assertEqual(self._pair(2022)["increase_percent"], Decimal("17.50"))

    def test_homestead_cap_is_not_year_gated(self):
        # The 23.23 10% homestead cap long predates S.B. 2, so a 2022
        # row on the 10% limit is still correctly within it.
        status = self._pair(2022, flag="Y", appraised="440000")
        self.assertEqual(status["cap_type"], "homestead")
        self.assertEqual(status["limit_percent"], Decimal("10"))
        self.assertEqual(status["status"], "within_limit")
