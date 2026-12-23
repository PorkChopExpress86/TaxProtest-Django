"""Tests for counties/common/tax_evaluation.py."""

from __future__ import annotations

from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from counties.common.tax_evaluation import (
    evaluate_assessment_history,
    history_availability_notice,
    year_over_year_percent,
)
from counties.common.tax_models import AssessmentHistory


class YearOverYearPercentTests(SimpleTestCase):
    def test_percentage_increase(self):
        result = year_over_year_percent(110, 100)
        self.assertEqual(result, Decimal("10.00"))

    def test_percentage_decrease(self):
        result = year_over_year_percent(90, 100)
        self.assertEqual(result, Decimal("-10.00"))

    def test_prior_is_none_returns_none(self):
        self.assertIsNone(year_over_year_percent(100, None))

    def test_prior_is_zero_returns_none(self):
        self.assertIsNone(year_over_year_percent(100, 0))

    def test_current_is_none_returns_none(self):
        self.assertIsNone(year_over_year_percent(None, 100))


class HistoryAvailabilityNoticeTests(SimpleTestCase):
    def test_empty_history_returns_unavailable_notice(self):
        notice = history_availability_notice([], 2026)
        self.assertIn("unavailable", notice)

    def test_no_gaps_returns_empty_string(self):
        history = [
            {"tax_year": 2026, "assessed_value": 100},
            {"tax_year": 2025, "assessed_value": 90},
            {"tax_year": 2024, "assessed_value": 80},
        ]
        notice = history_availability_notice(history, 2026)
        self.assertEqual(notice, "")

    def test_gaps_reported_in_notice(self):
        history = [
            {"tax_year": 2026, "assessed_value": 100},
            {"tax_year": 2024, "assessed_value": 80},
        ]
        notice = history_availability_notice(history, 2026)
        self.assertIn("2025", notice)

    @staticmethod
    def _covered(year: int, status: str, assessed: int | None = None) -> dict:
        return {"tax_year": year, "assessed_value": assessed, "coverage_status": status}

    def test_older_unavailable_years_are_gaps_and_older_not_yet_assessed_years_are_not(self):
        history = [
            self._covered(2026, "available", 100),
            self._covered(2025, "not_yet_assessed"),
            self._covered(2024, "unavailable"),
            self._covered(2023, "not_yet_assessed"),
            self._covered(2022, "unavailable"),
        ]
        notice = history_availability_notice(history, 2026)
        self.assertEqual(notice, "Assessment history gaps: 2022, 2024")

    def test_a_not_yet_assessed_year_after_the_first_assessed_one_is_a_gap(self):
        history = [
            self._covered(2026, "not_yet_assessed"),
            self._covered(2025, "available", 100),
            self._covered(2024, "not_yet_assessed"),
            self._covered(2023, "available", 80),
            self._covered(2022, "not_yet_assessed"),
        ]
        notice = history_availability_notice(history, 2026)
        self.assertEqual(notice, "Assessment history gaps: 2024, 2026")

    def test_years_before_the_first_stored_record_are_not_gaps(self):
        notice = history_availability_notice([{"tax_year": 2026, "assessed_value": 100}], 2026)
        self.assertEqual(notice, "")


class EvaluateAssessmentHistoryTests(TestCase):
    def test_evaluates_history_ordered_by_tax_year(self):
        AssessmentHistory.objects.create(
            county="harris",
            account_number="ACC123",
            tax_year=2025,
            assessed_value=Decimal("100000"),
            appraised_value=Decimal("100000"),
            market_value=Decimal("100000"),
        )
        AssessmentHistory.objects.create(
            county="harris",
            account_number="ACC123",
            tax_year=2026,
            assessed_value=Decimal("110000"),
            appraised_value=Decimal("110000"),
            market_value=Decimal("110000"),
        )

        rows = evaluate_assessment_history("harris", "ACC123", limit=5, has_typed_cap_flag=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tax_year"], 2026)
        self.assertEqual(rows[0]["increase_percent"], Decimal("10.00"))
        self.assertIn("cap_status", rows[0])
        self.assertEqual(rows[1]["tax_year"], 2025)
        self.assertIsNone(rows[1]["increase_percent"])

    def test_a_county_that_names_no_capped_value_column_gets_no_capped_value_or_change(self):
        for tax_year, value in ((2026, "110000"), (2025, "100000")):
            AssessmentHistory.objects.create(
                county="harris",
                account_number="ACC123",
                tax_year=tax_year,
                assessed_value=Decimal(value),
                appraised_value=Decimal(value),
                market_value=Decimal(value),
            )

        row = evaluate_assessment_history("harris", "ACC123")[0]

        self.assertIsNone(row["capped_value"])
        self.assertIsNone(row["capped_increase_percent"])
        self.assertEqual(row["cap_status"]["increase_percent"], Decimal("10.00"))

    def test_each_row_says_whether_the_county_reports_a_cap(self):
        for county in ("harris", "brazos"):
            for tax_year, flag in ((2026, "Y"), (2025, "N"), (2024, ""), (2023, "Pending")):
                AssessmentHistory.objects.create(
                    county=county, account_number="ACC123", tax_year=tax_year, cap_account=flag
                )
            with self.subTest(county=county):
                rows = evaluate_assessment_history(county, "ACC123")

                self.assertEqual(
                    {row["tax_year"]: row["cap_reported"] for row in rows},
                    {2026: True, 2025: False, 2024: False, 2023: False},
                )
