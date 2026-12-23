from __future__ import annotations

from decimal import Decimal

from django.test import TestCase

from counties.common.tax_impact import calculate_tax_impact
from counties.common.tax_models import AssessmentHistory, PropertyJurisdictionExemption, TaxUnitRate


class TaxImpactCalculatorTests(TestCase):
    def setUp(self):
        AssessmentHistory.objects.create(
            account_number="TAX001",
            tax_year=2026,
            assessed_value=Decimal("300000"),
        )

    def test_complete_inputs_compute_exact_totals(self):
        TaxUnitRate.objects.create(
            tax_year=2026,
            tax_unit_code="U1",
            tax_unit_name="Unit 1",
            adopted_rate=Decimal("0.020000"),
        )
        TaxUnitRate.objects.create(
            tax_year=2026,
            tax_unit_code="U2",
            tax_unit_name="Unit 2",
            adopted_rate=Decimal("0.010000"),
        )

        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            tax_unit_name="Unit 1",
            taxable_value=Decimal("300000"),
            exemption_code="HS",
            exemption_amount=Decimal("40000"),
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U2",
            tax_unit_name="Unit 2",
            taxable_value=Decimal("300000"),
            exemption_code="OV65",
            exemption_percent=Decimal("10"),
        )

        for code in ("U1", "U2"):
            PropertyJurisdictionExemption.objects.create(
                account_number="TAX001",
                tax_year=2026,
                tax_unit_code=code,
                taxable_value=Decimal("300000"),
                exemption_code="",
            )
        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))

        self.assertEqual(result.completeness, "complete")
        self.assertEqual(result.current_tax_owed, Decimal("7900.00"))
        self.assertEqual(result.median_tax_owed, Decimal("6450.00"))
        self.assertEqual(result.estimated_savings, Decimal("1450.00"))
        self.assertFalse(result.warnings)

    def test_a_capped_base_saves_nothing_until_the_median_is_below_the_capped_value(self):
        TaxUnitRate.objects.create(
            tax_year=2026, tax_unit_code="U1", adopted_rate=Decimal("0.020000")
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            taxable_value=Decimal("275000"),
            exemption_code="",
        )

        for median, savings in (("400000", "0.00"), ("275000", "0.00"), ("274000", "20.00")):
            with self.subTest(median=median):
                result = calculate_tax_impact("TAX001", 2026, Decimal(median))

                self.assertEqual(result.completeness, "complete")
                self.assertEqual(result.estimated_savings, Decimal(savings))

    def test_partial_inputs_emit_warnings_and_partial_totals(self):
        TaxUnitRate.objects.create(
            tax_year=2026,
            tax_unit_code="U1",
            tax_unit_name="Unit 1",
            adopted_rate=Decimal("0.020000"),
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            tax_unit_name="Unit 1",
            taxable_value=Decimal("300000"),
            exemption_code="",
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U2",
            tax_unit_name="Unit 2",
            taxable_value=Decimal("300000"),
            exemption_code="",
        )

        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))

        self.assertEqual(result.completeness, "partial")
        self.assertEqual(result.current_tax_owed, Decimal("6000.00"))
        self.assertTrue(result.warnings)
        self.assertEqual(len(result.per_unit_breakdown), 2)

    def rated_unit(self, code="U1", rate="0.020000"):
        TaxUnitRate.objects.create(
            tax_year=2026, tax_unit_code=code, tax_unit_name=f"Unit {code}", adopted_rate=rate
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code=code,
            tax_unit_name=f"Unit {code}",
            taxable_value=Decimal("300000"),
            exemption_code="",
        )

    def test_missing_median_is_partial_and_claims_no_savings(self):
        self.rated_unit()
        for median in (None, Decimal("-1")):
            with self.subTest(median=median):
                result = calculate_tax_impact("TAX001", 2026, median)
                self.assertEqual(result.completeness, "partial")
                self.assertEqual(result.current_tax_owed, Decimal("6000.00"))
                self.assertEqual(result.estimated_savings, Decimal("0"))
                self.assertIsNone(result.per_unit_breakdown[0]["median_tax_amount"])
                self.assertIsNone(result.per_unit_breakdown[0]["median_taxable_value"])
                self.assertIn("Median assessed value is missing", " ".join(result.warnings))

    def test_effective_rate_is_the_total_of_levied_unit_rates(self):
        self.rated_unit("U1", "0.020000")
        self.rated_unit("U2", "0.010000")
        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))
        self.assertEqual(result.effective_rate, Decimal("0.030000"))

    def unit_without_a_base(self, code: str) -> None:
        self.rated_unit(code, "0.010000")
        PropertyJurisdictionExemption.objects.filter(tax_unit_code=code).update(taxable_value=None)

    def test_effective_rate_leaves_out_a_rated_unit_that_was_not_priced(self):
        self.rated_unit("U1", "0.020000")
        self.unit_without_a_base("U2")

        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))

        self.assertEqual(result.completeness, "partial")
        self.assertEqual(result.effective_rate, Decimal("0.020000"))

    def test_units_without_a_base_warn_once_between_them(self):
        self.unit_without_a_base("U1")
        self.unit_without_a_base("U2")

        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))

        self.assertEqual(
            result.warnings,
            [
                "One or more units are missing current taxable/assessed value.",
                "Tax impact is partial because one or more required inputs were missing.",
            ],
        )
        self.assertEqual(
            [row["warning"] for row in result.per_unit_breakdown], ["Missing taxable value"] * 2
        )

    def test_non_levying_units_need_no_rate_and_say_why(self):
        self.rated_unit()
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="TZ",
            tax_unit_name="Reinvestment zone",
            taxable_value=Decimal("300000"),
            exemption_code="",
        )
        result = calculate_tax_impact(
            "TAX001",
            2026,
            Decimal("250000"),
            non_levying={"TZ": "Tax increment reinvestment zone; it levies no tax"},
        )
        self.assertEqual(result.completeness, "complete")
        self.assertEqual(result.current_tax_owed, Decimal("6000.00"))
        self.assertFalse(result.warnings)
        zone = next(row for row in result.per_unit_breakdown if row["tax_unit_code"] == "TZ")
        self.assertIsNone(zone["rate"])
        self.assertIsNone(zone["current_tax_amount"])
        self.assertEqual(zone["warning"], "Tax increment reinvestment zone; it levies no tax")

    def test_exemption_precedence_fixed_then_percent(self):
        TaxUnitRate.objects.create(
            tax_year=2026,
            tax_unit_code="U1",
            adopted_rate=Decimal("0.020000"),
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            taxable_value=Decimal("300000"),
            exemption_code="A",
            exemption_amount=Decimal("10000"),
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            taxable_value=Decimal("300000"),
            exemption_code="B",
            exemption_percent=Decimal("10"),
        )

        PropertyJurisdictionExemption.objects.create(
            account_number="TAX001",
            tax_year=2026,
            tax_unit_code="U1",
            taxable_value=Decimal("300000"),
            exemption_code="",
        )
        result = calculate_tax_impact("TAX001", 2026, Decimal("250000"))

        self.assertEqual(result.current_tax_owed, Decimal("5220.00"))
        self.assertEqual(result.median_tax_owed, Decimal("4320.00"))
        self.assertEqual(result.estimated_savings, Decimal("900.00"))


class PartialUnitTests(TestCase):
    """A unit that covers part of a property taxes the same part of the target."""

    def unit(self, base: str | None, whole: str | None) -> None:
        """One unit at 1% whose base is ``base`` of a property worth ``whole``."""
        TaxUnitRate.objects.create(
            tax_year=2026, tax_unit_code="U1", adopted_rate=Decimal("0.010000")
        )
        PropertyJurisdictionExemption.objects.create(
            account_number="PART",
            tax_year=2026,
            tax_unit_code="U1",
            taxable_value=base,
            assessed_value=whole,
            exemption_code="",
        )

    def taxable(self, target: str) -> tuple[object, object]:
        [row] = calculate_tax_impact("PART", 2026, Decimal(target)).per_unit_breakdown
        return row["current_taxable_value"], row["median_taxable_value"]

    def test_the_target_is_reduced_by_the_units_share(self):
        self.unit("120000", "400000")

        result = calculate_tax_impact("PART", 2026, Decimal("300000"))

        self.assertEqual(result.completeness, "complete")
        # The unit covers 30%, so it taxes 90,000 of a 300,000 target.
        self.assertEqual(result.current_tax_owed, Decimal("1200.00"))
        self.assertEqual(result.median_tax_owed, Decimal("900.00"))
        self.assertEqual(result.estimated_savings, Decimal("300.00"))

    def test_exemptions_come_off_the_units_share_of_the_target(self):
        self.unit("120000", "400000")
        PropertyJurisdictionExemption.objects.create(
            account_number="PART",
            tax_year=2026,
            tax_unit_code="U1",
            exemption_code="RES",
            exemption_amount=Decimal("20000"),
            exemption_percent=Decimal("10"),
        )

        self.assertEqual(self.taxable("300000"), (Decimal("90000.00"), Decimal("63000.00")))

    def test_a_target_at_the_whole_value_equals_the_units_base(self):
        """A share that does not divide evenly must not show a cent of savings."""
        self.unit("99999999999.97", "299999999999.99")

        self.assertEqual(
            self.taxable("299999999999.99"),
            (Decimal("99999999999.97"), Decimal("99999999999.97")),
        )

    def test_a_unit_that_covers_none_of_the_property_taxes_none_of_the_target(self):
        self.unit("0", "400000")

        self.assertEqual(self.taxable("300000"), (Decimal("0.00"), Decimal("0.00")))

    def test_a_unit_is_not_partial_unless_its_base_is_below_the_whole_value(self):
        for name, base, whole in (
            ("rows imported before the whole value was kept", "400000", "400000"),
            ("whole value unknown", "400000", None),
            ("base above the whole value", "400000", "350000"),
            ("worth nothing", "0", "0"),
        ):
            with self.subTest(name):
                PropertyJurisdictionExemption.objects.all().delete()
                TaxUnitRate.objects.all().delete()
                self.unit(base, whole)

                self.assertEqual(self.taxable("300000"), (Decimal(base), Decimal("300000.00")))


class TaxYearFallbackTests(TestCase):
    """A county can have jurisdiction rows and rates without assessment history."""

    def setUp(self):
        PropertyJurisdictionExemption.objects.create(
            account_number="ACCTFALLBACK",
            tax_year=2025,
            county="harris",
            tax_unit_code="001",
            tax_unit_name="HOUSTON ISD",
            exemption_code="",
            taxable_value=Decimal("100000"),
            assessed_value=Decimal("100000"),
        )
        TaxUnitRate.objects.create(
            tax_year=2025,
            county="harris",
            tax_unit_code="001",
            adopted_rate=Decimal("0.01000000"),
        )

    def test_year_falls_back_to_the_jurisdiction_rows(self):
        result = calculate_tax_impact(
            "ACCTFALLBACK", tax_year=None, median_assessed_value=Decimal("100000")
        )

        self.assertEqual(result.tax_year, 2025)
        self.assertEqual(result.completeness, "complete")
        self.assertEqual(result.current_tax_owed, Decimal("1000.00"))

    def test_a_newer_assessment_year_does_not_override_a_costable_one(self):
        """History reaching 2026 while the jurisdiction extract is still 2025 is
        the normal state: the two come from different HCAD archives. Costing
        2026 would find no taxing units and report "missing"."""
        AssessmentHistory.objects.create(
            account_number="ACCTFALLBACK",
            tax_year=2026,
            county="harris",
            assessed_value=Decimal("120000"),
        )

        result = calculate_tax_impact(
            "ACCTFALLBACK", tax_year=None, median_assessed_value=Decimal("100000")
        )

        self.assertEqual(result.tax_year, 2025)
        self.assertEqual(result.completeness, "complete")
        self.assertEqual(result.current_tax_owed, Decimal("1000.00"))

    def test_an_explicit_year_is_still_honoured(self):
        result = calculate_tax_impact("ACCTFALLBACK", tax_year=2019, median_assessed_value=None)

        self.assertEqual(result.tax_year, 2019)
        self.assertEqual(result.completeness, "missing")

    def test_history_supplies_the_year_when_no_jurisdiction_rows_exist(self):
        PropertyJurisdictionExemption.objects.all().delete()
        AssessmentHistory.objects.create(
            account_number="ACCTFALLBACK",
            tax_year=2023,
            county="harris",
            assessed_value=Decimal("80000"),
        )

        result = calculate_tax_impact("ACCTFALLBACK", tax_year=None, median_assessed_value=None)

        self.assertEqual(result.tax_year, 2023)
        self.assertEqual(result.completeness, "missing")

    def test_another_countys_rows_do_not_supply_the_year(self):
        result = calculate_tax_impact(
            "ACCTFALLBACK", tax_year=None, median_assessed_value=None, county="brazos"
        )

        self.assertIsNone(result.tax_year)
        self.assertEqual(result.completeness, "missing")
