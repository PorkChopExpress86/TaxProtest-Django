"""Tests for import_hcad_jur_exempt.

The fixtures mirror the real 2025 export's shape exactly (tab-delimited, header
row, HCAD's own column names), including the two properties that motivated the
loader's design: one with no exemption, and one whose homestead + historical
exemptions stack to zero out a district.
"""

from __future__ import annotations

import random
import shutil
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings

from counties.common.tax_impact import calculate_tax_impact
from counties.common.tax_models import AssessmentHistory, PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.management.commands.import_hcad_jur_exempt import Command
from counties.harris.models import PropertyRecord
from counties.harris.replacement_guard import ReplacementShrinkError

RATE_HEADER = "RP_TYPE\ttax_dist\tname\texempt_cd\tprop\tcurr\texempt_val\texempt_rate"
VALUE_HEADER = "acct\ttax_district\ttp_cd\tpct_district\tappraised_val\ttaxable_val"
EXEMPT_HEADER = "acct\ttax_district\texempt_cat\texempt_val"
DSCR_HEADER = "exempt_cat\texemption_dscr"


class ImportHcadJurExemptTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._write_default_fixture()

        PropertyRecord.objects.create(
            address="1 Plain St",
            city="Houston",
            zipcode="77002",
            account_number="0000000000001",
            state_class="A1",
            is_residential=True,
            assessed_value=Decimal("698360"),
        )
        PropertyRecord.objects.create(
            address="2 Homestead Ave",
            city="Houston",
            zipcode="77002",
            account_number="0000000000002",
            state_class="A1",
            is_residential=True,
            assessed_value=Decimal("693903"),
        )

    # ---------------------------------------------------------------- fixtures

    def _write(self, name: str, header: str, rows: list[str]) -> None:
        (self.dir / name).write_text("\n".join([header, *rows]) + "\n", encoding="latin-1")

    def _write_default_fixture(self, *, value_rows=None, exempt_rows=None) -> None:
        # One rate row per (district, exemption code) -- the real file repeats
        # the rate and name across every exemption code for a district.
        self._write(
            "jur_tax_dist_exempt_value_rate.txt",
            RATE_HEADER,
            [
                "Real\t001\tHOUSTON ISD\tRES\t0.868300\t0.878300\t65000\t0.000000",
                "Real\t001\tHOUSTON ISD\tHIS\t0.868300\t0.878300\t0\t0.000000",
                "Real\t040\tHARRIS COUNTY\tRES\t0.370000\t0.380960\t0\t0.000000",
                "Real\t061\tCITY OF HOUSTON\tRES\t0.510000\t0.519190\t0\t0.000000",
                # Personal-property rows must be ignored.
                "Personal\t900\tPP DISTRICT\tRES\t1.000000\t2.000000\t0\t0.000000",
            ],
        )
        self._write(
            "jur_exemption_dscr.txt",
            DSCR_HEADER,
            ["RES\tResidential Homestead", "HIS\tHistorical", "TOT\tTotal"],
        )
        self._write(
            "jur_value.txt",
            VALUE_HEADER,
            (
                value_rows
                if value_rows is not None
                else [
                    # No exemptions: taxable == appraised.
                    "0000000000001\t001\tI\t1.0000\t698360\t698360",
                    "0000000000002\t040\tT\t1.0000\t698360\t698360",
                    # Homestead: taxable is net of the exemption.
                    "0000000000002\t001\tI\t1.0000\t693903\t505330",
                    # Homestead + historical stack to zero out this district.
                    "0000000000002\t061\tC\t1.0000\t693903\t0",
                ]
            ),
        )
        self._write(
            "jur_exempt.txt",
            EXEMPT_HEADER,
            (
                exempt_rows
                if exempt_rows is not None
                else [
                    "0000000000001\t001\tNONE\t",
                    "0000000000002\t040\tNONE\t",
                    "0000000000002\t001\tRES\t188573",
                    "0000000000002\t061\tRES\t48573",
                    "0000000000002\t061\tHIS\t645330",
                ]
            ),
        )

    def _run(self, *args):
        call_command("import_hcad_jur_exempt", "--tax-year", "2025", "--path", str(self.dir), *args)

    # ---------------------------------------------------------------- rates

    def test_rates_are_converted_from_per_100_dollars_to_fractional(self):
        self._run()

        houston_isd = TaxUnitRate.objects.get(tax_year=2025, county="harris", tax_unit_code="001")
        # Published as 0.878300 per $100.
        self.assertEqual(houston_isd.adopted_rate, Decimal("0.00878300"))
        self.assertEqual(houston_isd.tax_unit_name, "HOUSTON ISD")

    def test_only_real_property_districts_get_rates(self):
        self._run()

        codes = set(
            TaxUnitRate.objects.filter(county="harris").values_list("tax_unit_code", flat=True)
        )
        self.assertEqual(codes, {"001", "040", "061"})

    def test_proposed_rate_can_be_selected_instead(self):
        self._run("--rate-column", "prop")

        rate = TaxUnitRate.objects.get(tax_year=2025, tax_unit_code="001", county="harris")
        self.assertEqual(rate.adopted_rate, Decimal("0.00868300"))

    def test_a_zero_published_rate_is_not_stored_as_adopted(self):
        # HCAD publishes 0.000000 until a unit adopts its current-year rate.
        self._write(
            "jur_tax_dist_exempt_value_rate.txt",
            RATE_HEADER,
            [
                "Real\t001\tHOUSTON ISD\tRES\t0.868300\t0.000000\t65000\t0.000000",
                "Real\t040\tHARRIS COUNTY\tRES\t0.370000\t0.380960\t0\t0.000000",
            ],
        )
        self._run()
        self.assertEqual(
            list(
                TaxUnitRate.objects.filter(county="harris").values_list("tax_unit_code", flat=True)
            ),
            ["040"],
        )

    def test_rates_do_not_touch_another_county(self):
        TaxUnitRate.objects.create(
            tax_year=2025, county="brazos", tax_unit_code="001", adopted_rate=Decimal("0.01")
        )
        self._run()

        self.assertEqual(
            TaxUnitRate.objects.get(county="brazos", tax_unit_code="001").adopted_rate,
            Decimal("0.01"),
        )

    # ---------------------------------------------------------------- row shape

    def test_base_row_carries_gross_value_and_exemption_rows_carry_amounts(self):
        self._run()

        base = PropertyJurisdictionExemption.objects.get(
            account_number="0000000000002", tax_unit_code="001", exemption_code=""
        )
        # Gross, NOT HCAD's net 505330 -- calculate_tax_impact subtracts the
        # exemption itself, and would double-count against a net figure.
        self.assertEqual(base.taxable_value, Decimal("693903.00"))
        self.assertEqual(base.assessed_value, Decimal("693903.00"))
        self.assertIsNone(base.exemption_amount)
        self.assertEqual(base.tax_unit_name, "HOUSTON ISD")

        # Offset derived as gross - HCAD's net (693903 - 505330), which here
        # equals the itemised RES amount, and is coded from it.
        exemption = PropertyJurisdictionExemption.objects.get(
            account_number="0000000000002", tax_unit_code="001", exemption_code="RES"
        )
        self.assertEqual(exemption.exemption_amount, Decimal("188573.00"))
        self.assertEqual(exemption.exemption_description, "Residential Homestead")

    def test_placeholder_exemption_categories_are_not_stored(self):
        self._run()

        self.assertFalse(
            PropertyJurisdictionExemption.objects.filter(exemption_code__in=["NONE", ""])
            .exclude(exemption_code="")
            .exists()
        )
        # The blank code belongs to base rows only.
        self.assertEqual(PropertyJurisdictionExemption.objects.filter(exemption_code="").count(), 4)

    def test_duplicate_source_rows_are_deduplicated(self):
        """A repeated row must collapse to one, and must not be counted twice
        by the reconciliation either."""
        self._write_default_fixture(
            value_rows=[
                "0000000000001\t001\tI\t1.0000\t698360\t697360",
                "0000000000001\t001\tI\t1.0000\t698360\t697360",
            ],
            exempt_rows=[
                "0000000000001\t001\tRES\t1000",
                "0000000000001\t001\tRES\t1000",
            ],
        )
        self._run()

        rows = PropertyJurisdictionExemption.objects.filter(account_number="0000000000001")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(rows.get(exemption_code="RES").exemption_amount, Decimal("1000.00"))

    def test_rerunning_replaces_rather_than_duplicates(self):
        self._run()
        first = PropertyJurisdictionExemption.objects.filter(county="harris").count()
        self._run()

        self.assertEqual(
            PropertyJurisdictionExemption.objects.filter(county="harris").count(), first
        )

    def test_other_counties_rows_survive_the_replace(self):
        PropertyJurisdictionExemption.objects.create(
            account_number="000000010002",
            tax_year=2025,
            county="brazos",
            tax_unit_code="G1",
            exemption_code="",
        )
        self._run()

        self.assertTrue(
            PropertyJurisdictionExemption.objects.filter(county="brazos", tax_year=2025).exists()
        )

    # ---------------------------------------------------------------- scoping

    def test_defaults_to_accounts_already_ingested(self):
        self._write_default_fixture(
            value_rows=[
                "0000000000001\t001\tI\t1.0000\t698360\t698360",
                "9999999999999\t001\tI\t1.0000\t100000\t100000",
            ],
            exempt_rows=[],
        )
        self._run()

        stored = set(PropertyJurisdictionExemption.objects.values_list("account_number", flat=True))
        self.assertEqual(stored, {"0000000000001"})

    def test_all_accounts_flag_keeps_unmatched_accounts(self):
        self._write_default_fixture(
            value_rows=[
                "0000000000001\t001\tI\t1.0000\t698360\t698360",
                "9999999999999\t001\tI\t1.0000\t100000\t100000",
            ],
            exempt_rows=[],
        )
        self._run("--all-accounts")

        stored = set(PropertyJurisdictionExemption.objects.values_list("account_number", flat=True))
        self.assertEqual(stored, {"0000000000001", "9999999999999"})

    # ---------------------------------------------------------------- safety

    def test_applied_offset_wins_when_itemisation_says_less(self):
        """~7k real pairs show a reduction jur_exempt.txt never itemises.

        The stored offset must come from taxable_val, or the report would show
        a tax bill higher than the one HCAD actually levies.
        """
        self._write_default_fixture(
            value_rows=["0000000000001\t001\tI\t1.0000\t455082\t159066"],
            exempt_rows=["0000000000001\t001\tNONE\t"],
        )
        self._run()

        offset = PropertyJurisdictionExemption.objects.get(
            account_number="0000000000001", tax_unit_code="001", exemption_code="EXEMPT"
        )
        self.assertEqual(offset.exemption_amount, Decimal("296016.00"))
        self.assertIn("not itemised", offset.exemption_description)

    def test_no_offset_row_when_itemisation_says_more(self):
        """~19k real pairs itemise a homestead that taxable_val does not reflect.

        Nothing was actually taken off, so nothing may be subtracted.
        """
        self._write_default_fixture(
            value_rows=["0000000000001\t001\tI\t1.0000\t303472\t303472"],
            exempt_rows=["0000000000001\t001\tRES\t84127"],
        )
        self._run()

        rows = PropertyJurisdictionExemption.objects.filter(account_number="0000000000001")
        self.assertEqual([r.exemption_code for r in rows], [""])
        self.assertEqual(rows.get().taxable_value, Decimal("303472.00"))

    def test_stacked_exemption_codes_are_named_on_the_offset_row(self):
        self._run()

        offset = PropertyJurisdictionExemption.objects.exclude(exemption_code="").get(
            account_number="0000000000002", tax_unit_code="061"
        )
        self.assertEqual(offset.exemption_code, "HIS+RES")
        # HIS 645,330 + RES 48,573 == the full 693,903 appraised value.
        self.assertEqual(offset.exemption_amount, Decimal("693903.00"))
        self.assertEqual(offset.exemption_description, "Historical + Residential Homestead")

    def test_a_failed_verification_leaves_no_rates_behind(self):
        """Rates and rows commit together, or not at all."""
        with patch.object(Command, "_verify_applied", return_value=7):
            with self.assertRaises(CommandError) as ctx:
                self._run()

        self.assertIn("Post-insert verification failed", str(ctx.exception))
        self.assertFalse(TaxUnitRate.objects.exists())
        self.assertFalse(PropertyJurisdictionExemption.objects.exists())

    def test_dry_run_writes_nothing(self):
        self._run("--dry-run")

        self.assertFalse(PropertyJurisdictionExemption.objects.exists())
        self.assertFalse(TaxUnitRate.objects.exists())

    def _legacy_roots(self) -> tuple[Path, Path]:
        roots = tempfile.TemporaryDirectory()
        self.addCleanup(roots.cleanup)
        extract_root = Path(roots.name) / "extracted"
        download_root = Path(roots.name) / "downloads"
        extract_root.mkdir()
        download_root.mkdir()
        return extract_root, download_root

    def _run_default_path(self, extract_root: Path, download_root: Path) -> None:
        with override_settings(HCAD_EXTRACT_DIR=extract_root, HCAD_DOWNLOAD_DIR=download_root):
            call_command("import_hcad_jur_exempt", "--tax-year", "2025")

    # The download_and_extract_hcad task extracts into the folder that the catalog names. These
    # layouts are spelled literally, not taken from the catalog, so a changed catalog name, which
    # would miss the folders already on disk, fails here.

    def test_default_path_reads_the_legacy_extract_directory(self):
        extract_root, download_root = self._legacy_roots()
        shutil.copytree(self.dir, extract_root / "Real_jur_exempt")

        self._run_default_path(extract_root, download_root)

        self.assertEqual(
            self._stored_rates(),
            {
                ("001", Decimal("0.00878300")),
                ("040", Decimal("0.00380960")),
                ("061", Decimal("0.00519190")),
            },
        )

    def test_default_path_extracts_the_legacy_download_archive(self):
        extract_root, download_root = self._legacy_roots()
        with zipfile.ZipFile(download_root / "Real_jur_exempt.zip", "w") as archive:
            for member in sorted(self.dir.glob("*.txt")):
                archive.write(member, member.name)

        self._run_default_path(extract_root, download_root)

        self.assertEqual(
            self._stored_rates(),
            {
                ("001", Decimal("0.00878300")),
                ("040", Decimal("0.00380960")),
                ("061", Decimal("0.00519190")),
            },
        )

    def test_a_missing_optional_description_only_warns(self):
        (self.dir / "jur_exemption_dscr.txt").unlink()

        self._run()

        self.assertTrue(TaxUnitRate.objects.filter(county="harris", tax_year=2025).exists())

    def test_missing_directory_is_a_clear_error(self):
        with self.assertRaises(CommandError) as ctx:
            call_command(
                "import_hcad_jur_exempt", "--tax-year", "2025", "--path", "/nonexistent/dir"
            )
        self.assertEqual(str(ctx.exception), "Extract directory not found: /nonexistent/dir")

    def test_control_characters_in_source_fields_are_neutralised(self):
        """Four taxing-district names in the real 2025 export are a bare NUL byte,
        which PostgreSQL rejects outright."""
        self._write(
            "jur_tax_dist_exempt_value_rate.txt",
            RATE_HEADER,
            [
                "Real\t001\t\x00\tRES\t0.868300\t0.878300\t0\t0.000000",
                "Real\t040\tHARRIS\x00COUNTY\tRES\t0.370000\t0.380960\t0\t0.000000",
            ],
        )
        self._write(
            "jur_value.txt",
            VALUE_HEADER,
            ["0000000000001\t001\tI\t1.0000\t100000\t100000"],
        )
        self._write("jur_exempt.txt", EXEMPT_HEADER, [])
        self._run()

        self.assertEqual(
            TaxUnitRate.objects.get(tax_unit_code="001", county="harris").tax_unit_name, ""
        )
        self.assertEqual(
            TaxUnitRate.objects.get(tax_unit_code="040", county="harris").tax_unit_name,
            "HARRIS COUNTY",
        )

    def test_missing_source_file_is_a_clear_error(self):
        (self.dir / "jur_value.txt").unlink()

        with self.assertRaises(CommandError) as ctx:
            self._run()

        self.assertIn("jur_value.txt", str(ctx.exception))

    def _stored(self) -> set[tuple]:
        return set(
            PropertyJurisdictionExemption.objects.filter(
                county="harris", tax_year=2025
            ).values_list("account_number", "tax_unit_code", "exemption_code", "taxable_value")
        )

    def _stored_rates(self) -> set[tuple]:
        return set(
            TaxUnitRate.objects.filter(county="harris", tax_year=2025).values_list(
                "tax_unit_code", "adopted_rate"
            )
        )

    def test_renamed_acct_column_raises_and_keeps_the_existing_year(self):
        self._run()
        stored, rates = self._stored(), self._stored_rates()
        self._write(
            "jur_value.txt",
            "account\ttax_district\ttp_cd\tpct_district\tappraised_val\ttaxable_val",
            ["0000000000001\t001\tI\t1.0000\t698360\t698360"],
        )

        with self.assertRaises(CommandError) as ctx:
            self._run()

        self.assertEqual(
            str(ctx.exception),
            f"Could not read the files in {self.dir}: jur_value.txt: missing required column(s) "
            "acct; header is account, tax_district, tp_cd, pct_district, appraised_val, "
            "taxable_val",
        )
        self.assertEqual(self._stored(), stored)
        self.assertEqual(self._stored_rates(), rates)

    def test_reload_far_below_the_existing_year_is_refused(self):
        self._run()
        stored, rates = self._stored(), self._stored_rates()
        # 4 (account, unit) pairs are live; a reload of 1 is under half of them.
        self._write_default_fixture(
            value_rows=["0000000000001\t001\tI\t1.0000\t698360\t698360"], exempt_rows=[]
        )

        with self.assertRaises(ReplacementShrinkError):
            self._run()

        self.assertEqual(self._stored(), stored)
        self.assertEqual(self._stored_rates(), rates)

    def test_reload_that_stages_nothing_is_refused_even_into_an_empty_year(self):
        self._write_default_fixture(
            value_rows=["9999999999999\t001\tI\t1.0000\t100000\t100000"], exempt_rows=[]
        )

        with self.assertRaises(ReplacementShrinkError):
            self._run()

        self.assertFalse(TaxUnitRate.objects.exists())

    def test_embedded_quote_does_not_merge_rows(self):
        self._write(
            "jur_tax_dist_exempt_value_rate.txt",
            RATE_HEADER,
            [
                'Real\t001\t"HOUSTON ISD\tRES\t0.868300\t0.878300\t0\t0.000000',
                "Real\t040\tHARRIS COUNTY\tRES\t0.370000\t0.380960\t0\t0.000000",
            ],
        )
        self._run()

        self.assertEqual(
            self._stored_rates(), {("001", Decimal("0.00878300")), ("040", Decimal("0.00380960"))}
        )


class TaxImpactEndToEndTests(TestCase):
    """The point of the loader: a real Harris tax-impact figure comes out."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        PropertyRecord.objects.create(
            address="2 Homestead Ave",
            city="Houston",
            zipcode="77002",
            account_number="0000000000002",
            state_class="A1",
            is_residential=True,
            assessed_value=Decimal("693903"),
        )
        AssessmentHistory.objects.create(
            account_number="0000000000002",
            tax_year=2025,
            county="harris",
            assessed_value=Decimal("693903"),
        )

        (self.dir / "jur_tax_dist_exempt_value_rate.txt").write_text(
            RATE_HEADER + "\nReal\t001\tHOUSTON ISD\tRES\t0.868300\t0.878300\t65000\t0.000000\n",
            encoding="latin-1",
        )
        (self.dir / "jur_exemption_dscr.txt").write_text(
            DSCR_HEADER + "\nRES\tResidential Homestead\n", encoding="latin-1"
        )
        (self.dir / "jur_value.txt").write_text(
            VALUE_HEADER + "\n0000000000002\t001\tI\t1.0000\t693903\t505330\n", encoding="latin-1"
        )
        (self.dir / "jur_exempt.txt").write_text(
            EXEMPT_HEADER + "\n0000000000002\t001\tRES\t188573\n", encoding="latin-1"
        )

        call_command("import_hcad_jur_exempt", "--tax-year", "2025", "--path", str(self.dir))

    def test_current_tax_matches_hcad_taxable_times_the_published_rate(self):
        result = calculate_tax_impact(
            account_number="0000000000002", tax_year=2025, median_assessed_value=None
        )

        # Without a median the savings scenario is incomplete; the current tax is not.
        self.assertEqual(result.completeness, "partial")
        # HCAD's own net taxable (505,330) x 0.008783 -- recomputed from gross
        # minus the exemption, not read back from a stored net figure.
        self.assertEqual(result.current_tax_owed, Decimal("4438.31"))
        self.assertEqual(result.taxable_value_used, Decimal("505330.00"))

    def test_exemptions_apply_to_the_median_scenario_too(self):
        """Savings must compare like with like: both sides net of the homestead."""
        result = calculate_tax_impact(
            account_number="0000000000002",
            tax_year=2025,
            median_assessed_value=Decimal("600000"),
        )

        # median taxable = 600,000 - 188,573 = 411,427
        self.assertEqual(result.median_tax_owed, Decimal("3613.56"))
        self.assertEqual(result.estimated_savings, result.current_tax_owed - result.median_tax_owed)
        self.assertGreater(result.estimated_savings, Decimal("0"))

    def test_the_exemption_is_reported_in_the_summary(self):
        result = calculate_tax_impact(
            account_number="0000000000002", tax_year=2025, median_assessed_value=Decimal("600000")
        )

        [applied] = result.exemptions_summary
        self.assertEqual(applied["exemption_code"], "RES")
        self.assertEqual(applied["description"], "Residential Homestead")
        self.assertEqual(applied["fixed_amount"], Decimal("188573.00"))
        self.assertEqual(applied["before_current"], Decimal("693903.00"))
        self.assertEqual(applied["after_current"], Decimal("505330.00"))


class ExemptionSplitTests(TestCase):
    """A percentage exemption shrinks with the value; a fixed one does not (#302)."""

    ACCOUNT = "0000000000009"

    def _import(
        self,
        units: dict[str, tuple[str, str, dict[str, str]]],
        rates: dict[tuple[str, str], str],
    ) -> None:
        """Load one account from ``unit: (capped value, taxable value, itemised amounts)``.

        ``rates`` holds the published ``exempt_rate`` by (unit, exemption code).
        """
        with tempfile.TemporaryDirectory() as tmp:
            for name, header, rows in (
                (
                    "jur_tax_dist_exempt_value_rate.txt",
                    RATE_HEADER,
                    [f"Real\t{unit}\tUNIT {unit}\tTOT\t1.0\t1.0\t0\t1.000000" for unit in units]
                    + [
                        f"Real\t{unit}\tUNIT {unit}\t{code}\t1.0\t1.0\t0\t{rate}"
                        for (unit, code), rate in rates.items()
                    ],
                ),
                ("jur_exemption_dscr.txt", DSCR_HEADER, ["RES\tResidential Homestead"]),
                (
                    "jur_value.txt",
                    VALUE_HEADER,
                    [
                        f"{self.ACCOUNT}\t{unit}\tI\t1.0000\t{capped}\t{taxable}"
                        for unit, (capped, taxable, _) in units.items()
                    ],
                ),
                (
                    "jur_exempt.txt",
                    EXEMPT_HEADER,
                    [
                        f"{self.ACCOUNT}\t{unit}\t{code}\t{amount}"
                        for unit, (_, _, itemised) in units.items()
                        for code, amount in (itemised or {"NONE": ""}).items()
                    ],
                ),
            ):
                (Path(tmp) / name).write_text("\n".join([header, *rows]) + "\n", encoding="latin-1")
            call_command(
                "import_hcad_jur_exempt", "--tax-year", "2025", "--path", tmp, "--all-accounts"
            )

    def _taxable(self, target: str) -> dict[str, tuple[Decimal, Decimal]]:
        """Each unit's (current, target) taxable value from the shared calculation."""
        result = calculate_tax_impact(self.ACCOUNT, 2025, Decimal(target))
        self.assertEqual(result.completeness, "complete")
        return {
            row["tax_unit_code"]: (row["current_taxable_value"], row["median_taxable_value"])
            for row in result.per_unit_breakdown
        }

    def test_a_percentage_exemption_shrinks_with_the_target_value(self):
        self._import({"040": ("300000", "240000", {"RES": "60000"})}, {("040", "RES"): "0.200000"})

        self.assertEqual(
            self._taxable("200000"), {"040": (Decimal("240000.00"), Decimal("160000.00"))}
        )

    def test_the_current_value_is_hcads_to_the_cent_over_every_unit(self):
        """No amount in whole cents splits these values exactly, and the remainders add up."""
        units = {f"{n:03}": ("300001", "200006", {"RES": "51000"}) for n in range(100, 110)}
        self._import(units, {(unit, "RES"): "0.170000" for unit in units})

        result = calculate_tax_impact(self.ACCOUNT, 2025, Decimal("250000"))

        self.assertEqual(result.taxable_value_used, Decimal("2000060.00"))
        # Each unit's rate is 1.0 per $100.
        self.assertEqual(result.current_tax_owed, Decimal("20000.60"))

    def test_a_target_at_the_current_value_never_saves_a_cent(self):
        """The split leaves 200,003.4981, and tax on it rounds down where HCAD's rounds up."""
        self._import(
            {"040": ("300001", "200003.50", {"RES": "51000"})}, {("040", "RES"): "0.170000"}
        )

        result = calculate_tax_impact(self.ACCOUNT, 2025, Decimal("300001"))

        self.assertEqual(result.current_tax_owed, Decimal("2000.04"))
        self.assertEqual(result.median_tax_owed, Decimal("2000.04"))
        self.assertEqual(result.estimated_savings, Decimal("0.00"))

    def test_each_kind_of_exemption_follows_its_own_rule(self):
        self._import(
            {
                # unit: (capped value, taxable value, itemised amounts)
                "NON": ("300000", "300000", {}),
                "FIX": ("300000", "160000", {"RES": "140000"}),
                "PCT": ("300000", "240000", {"RES": "60000"}),
                # 20% plus $50,000 for over-65, which HCAD folds into RES or itemises as V14.
                "FLD": ("300000", "190000", {"RES": "110000"}),
                "TWO": ("300000", "190000", {"RES": "60000", "V14": "50000"}),
                # Two percentages: 20% and 10%.
                "SUM": ("300000", "210000", {"RES": "60000", "HIS": "30000"}),
                # Only half the value is the homesite, so 20% takes 10% of the whole.
                "HLF": ("300000", "270000", {"RES": "30000"}),
                # HCAD took the value off, but itemises nothing.
                "UNX": ("300000", "240000", {}),
                # The published percentage is for another code.
                "OTH": ("300000", "240000", {"V14": "60000"}),
                # A category itemised at nothing is not in effect.
                "ZER": ("300000", "240000", {"RES": "0", "V14": "60000"}),
                # The property pays this unit nothing.
                "ALL": ("300000", "0", {"TOT": "300000"}),
            },
            {
                (unit, "RES"): "0.200000"
                for unit in ("PCT", "FLD", "TWO", "SUM", "HLF", "UNX", "OTH", "ZER")
            }
            | {("SUM", "HIS"): "0.100000", ("FIX", "RES"): "0.000000"},
        )

        self.assertEqual(
            self._taxable("200000"),
            {
                "NON": (Decimal("300000.00"), Decimal("200000.00")),
                "FIX": (Decimal("160000.00"), Decimal("60000.00")),
                "PCT": (Decimal("240000.00"), Decimal("160000.00")),
                "FLD": (Decimal("190000.00"), Decimal("110000.00")),
                "TWO": (Decimal("190000.00"), Decimal("110000.00")),
                "SUM": (Decimal("210000.00"), Decimal("140000.00")),
                "HLF": (Decimal("270000.00"), Decimal("180000.00")),
                "UNX": (Decimal("240000.00"), Decimal("140000.00")),
                "OTH": (Decimal("240000.00"), Decimal("140000.00")),
                "ZER": (Decimal("240000.00"), Decimal("140000.00")),
                "ALL": (Decimal("0.00"), Decimal("0.00")),
            },
        )

    def _offset(self, unit: str) -> tuple[Decimal | None, Decimal | None]:
        offset = PropertyJurisdictionExemption.objects.exclude(exemption_code="").get(
            tax_unit_code=unit
        )
        return offset.exemption_amount, offset.exemption_percent

    def test_a_split_is_stored_on_the_one_offset_row(self):
        self._import(
            {
                "MIX": ("300000", "190000", {"RES": "110000"}),
                # 100,000 / 300,000 is truncated, never rounded up, to 33.3333%.
                "CLP": ("300000", "200000", {"RES": "100000"}),
                # 200,000 / 300,000 would round up to 66.6667%.
                "TRN": ("300000", "100000", {"RES": "200000"}),
                "ALL": ("300000", "0", {"TOT": "300000"}),
            },
            {("MIX", "RES"): "0.2", ("CLP", "RES"): "1.0", ("TRN", "RES"): "1.0"},
        )

        self.assertEqual(
            PropertyJurisdictionExemption.objects.exclude(exemption_code="").count(), 4
        )
        # 190,000 / 0.8 = 237,500, which is 62,500 below the capped value.
        self.assertEqual(self._offset("MIX"), (Decimal("62500.00"), Decimal("20.0000")))
        # 200,000 / 0.666667 = 299,999.85.
        self.assertEqual(self._offset("CLP"), (Decimal("0.15"), Decimal("33.3333")))
        # 100,000 / 0.333334 = 299,999.40.
        self.assertEqual(self._offset("TRN"), (Decimal("0.60"), Decimal("66.6666")))
        self.assertEqual(self._offset("ALL"), (Decimal("300000.00"), None))

    def test_a_percentage_at_the_statutory_minimum_is_a_fixed_amount(self):
        self._import(
            {
                # 20% of 24,000 is under $5,000, so the owner gets $5,000.
                "LOW": ("24000", "19000", {"RES": "5000"}),
                "MIN": ("25000", "20000", {"RES": "5000"}),
                "OVR": ("25010", "20008", {"RES": "5002"}),
            },
            {(unit, "RES"): "0.200000" for unit in ("LOW", "MIN", "OVR")},
        )

        self.assertEqual(self._offset("LOW"), (Decimal("5000.00"), None))
        self.assertEqual(self._offset("MIN"), (Decimal("5000.00"), None))
        self.assertEqual(self._offset("OVR"), (Decimal("0.00"), Decimal("20.0000")))

    def test_every_split_matches_hcad_and_never_saves_more_than_a_fixed_amount(self):
        rng = random.Random(302)
        published = ["0.010000", "0.035000", "0.050000", "0.170000", "0.200000", "0.600000", "1.0"]
        units: dict[str, tuple[str, str, dict[str, str]]] = {}
        rates: dict[tuple[str, str], str] = {}
        for number in range(400):
            capped = Decimal(rng.randint(1, 10 ** rng.randint(3, 11)))
            taxable = Decimal(rng.randint(0, int(capped)))
            if number % 4 == 0:  # The files hold whole dollars; the columns hold cents.
                capped += Decimal(rng.randint(0, 99)) / 100
                taxable = min(capped, taxable + Decimal(rng.randint(0, 99)) / 100)
            unit = f"{number:03}"
            units[unit] = (str(capped), str(taxable), {"RES": "1"})
            rates[(unit, "RES")] = rng.choice(published)
        # The import checks itself too, and refuses to commit a value that is off.
        self._import(units, rates)

        below_everything = Decimal("500")
        for unit, (current, target) in self._taxable(str(below_everything)).items():
            capped, taxable = (Decimal(value) for value in units[unit][:2])
            with self.subTest(unit=unit, capped=capped, taxable=taxable, rate=rates[(unit, "RES")]):
                self.assertEqual(current, taxable)
                if capped < below_everything:
                    continue
                # A fixed amount saves the whole drop in value; a percentage saves less.
                fixed = max(Decimal("0"), taxable - (capped - below_everything))
                self.assertGreaterEqual(target, fixed)
                self.assertLessEqual(target, below_everything)

    def test_verification_catches_a_split_that_is_off_by_a_cent(self):
        self._import({"040": ("300000", "240000", {"RES": "60000"})}, {("040", "RES"): "0.200000"})
        offset = PropertyJurisdictionExemption.objects.exclude(exemption_code="").get()
        good = (offset.exemption_amount, offset.exemption_percent)
        cases = {
            "as stored": (good, 0),
            "amount a cent high": ((good[0] + Decimal("0.01"), good[1]), 1),
            "percentage a step high": ((good[0], good[1] + Decimal("0.0001")), 1),
            "percentage a step low": ((good[0], good[1] - Decimal("0.0001")), 1),
            "percentage dropped": ((good[0], None), 1),
        }
        for name, ((amount, percent), wrong) in cases.items():
            with self.subTest(name), connection.cursor() as cursor:
                PropertyJurisdictionExemption.objects.filter(pk=offset.pk).update(
                    exemption_amount=amount, exemption_percent=percent
                )
                self.assertEqual(Command()._verify_applied(cursor, 2025), wrong)

    def test_a_value_file_without_the_units_shares_is_refused(self):
        """Without them every partial unit would be priced on the whole target."""
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (
                ("jur_tax_dist_exempt_value_rate.txt", RATE_HEADER + "\n"),
                ("jur_value.txt", VALUE_HEADER.replace("\tpct_district", "") + "\n"),
                ("jur_exempt.txt", EXEMPT_HEADER + "\n"),
            ):
                (Path(tmp) / name).write_text(text, encoding="latin-1")
            with self.assertRaisesRegex(
                CommandError, r"jur_value\.txt: missing required column\(s\) pct_district;"
            ):
                call_command(
                    "import_hcad_jur_exempt", "--tax-year", "2025", "--path", tmp, "--all-accounts"
                )

    def test_a_rate_file_without_exemption_rates_is_refused(self):
        """Without them every percentage would be stored as fixed and overstate savings."""
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (
                ("jur_tax_dist_exempt_value_rate.txt", "RP_TYPE\ttax_dist\tname\tprop\tcurr\n"),
                ("jur_value.txt", VALUE_HEADER + "\n"),
                ("jur_exempt.txt", EXEMPT_HEADER + "\n"),
            ):
                (Path(tmp) / name).write_text(text, encoding="latin-1")
            with self.assertRaisesRegex(
                CommandError,
                r"jur_tax_dist_exempt_value_rate\.txt: missing required column\(s\) "
                "exempt_cd, exempt_rate;",
            ):
                call_command("import_hcad_jur_exempt", "--tax-year", "2025", "--path", tmp)


class PartialUnitImportTests(TestCase):
    """HCAD's ``pct_district`` below 1 means the unit covers part of the property (#312)."""

    def _import(self, *values: str, exempt: tuple[str, ...] = ()) -> None:
        """Load ``acct tax_district pct_district appraised_val taxable_val`` rows at 1%."""
        rows = [value.split() for value in values]
        with tempfile.TemporaryDirectory() as tmp:
            for name, header, lines in (
                (
                    "jur_tax_dist_exempt_value_rate.txt",
                    RATE_HEADER,
                    [
                        f"Real\t{unit}\tUNIT {unit}\tRES\t1.0\t1.0\t0\t0.200000"
                        for unit in sorted({row[1] for row in rows})
                    ],
                ),
                ("jur_exemption_dscr.txt", DSCR_HEADER, ["RES\tResidential Homestead"]),
                (
                    "jur_value.txt",
                    VALUE_HEADER,
                    [
                        f"{account}\t{unit}\tI\t{pct}\t{base}\t{taxable}"
                        for account, unit, pct, base, taxable in (
                            [cell.replace("_", " ") for cell in row] for row in rows
                        )
                    ],
                ),
                ("jur_exempt.txt", EXEMPT_HEADER, ["\t".join(row.split()) for row in exempt]),
            ):
                (Path(tmp) / name).write_text(
                    "\n".join([header, *lines]) + "\n", encoding="latin-1"
                )
            call_command(
                "import_hcad_jur_exempt", "--tax-year", "2025", "--path", tmp, "--all-accounts"
            )

    def _taxable(self, account: str, target: str) -> dict[str, tuple[Decimal, Decimal]]:
        """Each unit's (current, target) taxable value from the shared calculation."""
        return {
            row["tax_unit_code"]: (row["current_taxable_value"], row["median_taxable_value"])
            for row in calculate_tax_impact(account, 2025, Decimal(target)).per_unit_breakdown
        }

    def test_a_partial_unit_takes_its_share_of_the_target(self):
        self._import(
            "A1 001 1.0000 400000 400000",
            "A1 255 0.3000 120000 120000",
            "A1 257 0.7000 280000 280000",
        )

        self.assertEqual(
            self._taxable("A1", "300000"),
            {
                "001": (Decimal("400000.00"), Decimal("300000.00")),
                "255": (Decimal("120000.00"), Decimal("90000.00")),
                "257": (Decimal("280000.00"), Decimal("210000.00")),
            },
        )

    def test_a_property_partly_outside_the_county_has_no_unit_on_the_whole_of_it(self):
        """The whole value then comes from the largest share, 442,680 / 47.6% = 930,000.

        HCAD rounds the share to four decimals, so the whole value is taken from the top of
        that range: the target's share can come out a little high, which never adds savings.
        """
        self._import("A1 019 0.4760 442680 342728", "A1 675 0.0011 1023 1023")

        taxable = self._taxable("A1", "465000")

        self.assertEqual([current for current, _ in taxable.values()], [342728, 1023])
        # Half of the value, less the 99,952 exemption, is 121,388; 0.0011's own share is 511.50.
        self.assertGreaterEqual(taxable["019"][1], Decimal("121388"))
        self.assertLess(taxable["019"][1], Decimal("121412"))
        self.assertGreaterEqual(taxable["675"][1], Decimal("511.50"))
        self.assertLess(taxable["675"][1], Decimal("511.56"))
        # 0.4760 also fits a property worth 929,950, which must not show savings at that target.
        for current, target in self._taxable("A1", "929950").values():
            self.assertGreaterEqual(target, current)

    def test_the_share_is_the_one_hcads_values_show_when_the_rounded_one_differs(self):
        self._import(
            # HCAD publishes 0.0000 for units that cover the whole property, or a sliver of it.
            "A1 001 1.0000 400000 400000",
            "A1 014 0.0000 400000 400000",
            "A1 389 0.0000 8 8",
            "A1 040 0.0000 0 0",
            # A share of 1.0000 can be rounded too; the whole value is the highest of them.
            "A1 002 1.0000 399992 399992",
        )

        self.assertEqual(
            self._taxable("A1", "300000"),
            {
                "001": (Decimal("400000.00"), Decimal("300000.00")),
                "002": (Decimal("399992.00"), Decimal("300000.00")),
                "014": (Decimal("400000.00"), Decimal("300000.00")),
                "040": (Decimal("0.00"), Decimal("0.00")),
                "389": (Decimal("8.00"), Decimal("6.00")),
            },
        )

    def test_a_unit_whose_share_or_whole_value_is_unknown_takes_the_whole_target(self):
        self._import(
            "A1 001 1.0000 400000 400000",
            "A1 002 _ 120000 120000",
            "A2 001 1.0000 Not_Certified Not_Certified",
            "A2 002 0.0000 0 0",
        )

        self.assertEqual(
            self._taxable("A1", "300000")["002"], (Decimal("120000.00"), Decimal("300000.00"))
        )
        self.assertEqual(
            self._taxable("A2", "300000"),
            {"001": (None, None), "002": (Decimal("0.00"), Decimal("300000.00"))},
        )

    def test_the_whole_value_comes_only_from_a_unit_that_can_show_it(self):
        self._import(
            # One of the units on the whole property has no value yet.
            "A1 001 1.0000 400000 400000",
            "A1 002 1.0000 Not_Certified Not_Certified",
            "A1 255 0.3000 120000 120000",
            # HCAD publishes a share above 1 for one account, beside this whole value.
            "A2 001 1.0000 330687 330687",
            "A2 045 1.0002 330751 330751",
            "A2 255 0.5945 196593 196593",
            # A share of 0.0000 says nothing about the whole value.
            "A3 001 0.0000 400000 400000",
        )

        self.assertEqual(self._taxable("A1", "300000")["255"][1], Decimal("90000.00"))
        self.assertEqual(self._taxable("A2", "330687")["255"][1], Decimal("196593.00"))
        self.assertEqual(self._taxable("A3", "300000")["001"][1], Decimal("300000.00"))
        self.assertEqual(
            PropertyJurisdictionExemption.objects.get(account_number="A3").assessed_value,
            Decimal("400000.00"),
        )

    def test_one_propertys_whole_value_is_never_used_for_another(self):
        self._import(
            "A1 001 1.0000 400000 400000",
            "A1 002 0.5000 200000 200000",
            "A2 001 1.0000 800000 800000",
            "A2 002 0.2500 200000 200000",
        )

        self.assertEqual(self._taxable("A1", "300000")["002"][1], Decimal("150000.00"))
        self.assertEqual(self._taxable("A2", "300000")["002"][1], Decimal("75000.00"))

    def test_an_exemption_comes_off_the_units_own_part(self):
        self._import(
            "A1 001 1.0000 400000 320000",
            "A1 255 0.3000 120000 96000",
            exempt=("A1 001 RES 80000", "A1 255 RES 24000"),
        )

        # The published 20% comes off 120,000 now, and off 60,000 at the target.
        self.assertEqual(
            self._taxable("A1", "200000")["255"], (Decimal("96000.00"), Decimal("48000.00"))
        )
