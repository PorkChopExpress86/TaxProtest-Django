"""Tests for the import_brazos_tax_rates management command.

Mocks requests.get with a fixture HTML page matching BCAD's real published
table structure (a merged "<year> TAX RATES" heading row, a column-header
row, then one row per jurisdiction formatted "CODE – Name") -- see
docs/research/brazos-entity-tax-rates.md for the real page's exact shape.
"""

from __future__ import annotations

import tempfile
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazos.models import PropertyAccount
from counties.brazos.portal import RatesNotShown, certified_archive_name
from counties.brazos.readiness import BrazosActiveSnapshotReadiness
from counties.brazos.tests.test_bcad_archives import (
    CAD_LINK,
    GIS_LINK,
    JULY,
    NESTED_SEPTEMBER,
    NEWER_LONGITUDE,
    NEWER_PARCELS,
    NEWER_VALUE,
    OLDER_PARCELS,
    OLDER_VALUE,
    PROP_ID,
    YEAR,
    EnrichmentTestCase,
)
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_impact import calculate_tax_impact
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.common.tests.lost_session import (
    LOCK_CHECK,
    LOGGER,
    WARNING,
    LostSessionAssertions,
    session_ends_before,
)

FIXTURE_HTML = """
<html><body>
<table>
<tr><th colspan="4">2025 TAX RATES</th></tr>
<tr><th>JURISDICTION</th><th>M&amp;O</th><th>I&amp;S</th><th>TOTAL RATE</th></tr>
<tr><td>G1 – Brazos County</td><td>$0.389454</td><td>$0.030246</td><td>$0.419700</td></tr>
<tr><td>S1 – Bryan ISD</td><td>$0.676900</td><td>$0.270000</td><td>$0.946900</td></tr>
</table>
</body></html>
"""


def _mock_response(html: str) -> MagicMock:
    resp = MagicMock()
    resp.text = html
    resp.content = html.encode("utf-8")
    resp.raise_for_status = MagicMock()
    return resp


class ImportBrazosTaxRatesTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        context = self.settings(BCAD_DOWNLOAD_DIR=temp.name)
        context.enable()
        self.addCleanup(context.disable)

    def test_scrapes_and_upserts_rates_with_year_from_heading(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(FIXTURE_HTML),
        ):
            call_command("import_brazos_tax_rates")

        self.assertEqual(TaxUnitRate.objects.filter(county="brazos").count(), 2)
        source = ImportOperation.objects.get(intent="tax_rates").evidence["sources"][0]
        from pathlib import Path

        self.assertEqual(Path(source["path"]).read_text(), FIXTURE_HTML)
        self.assertEqual(source["source_year"], 2025)
        g1 = TaxUnitRate.objects.get(county="brazos", tax_unit_code="G1", tax_year=2025)
        self.assertEqual(g1.tax_unit_name, "Brazos County")
        # BCAD publishes $0.419700 per $100 of value -- tax_impact.py expects
        # a true fraction (0.02 = 2%), so this must be divided by 100, NOT
        # stored as the raw table value (a real bug caught by manual
        # end-to-end verification: it overcharged every Brazos tax estimate
        # by exactly 100x before this test existed).
        self.assertEqual(g1.adopted_rate, Decimal("0.004197").quantize(Decimal("0.00000000")))
        s1 = TaxUnitRate.objects.get(county="brazos", tax_unit_code="S1", tax_year=2025)
        self.assertEqual(s1.tax_unit_name, "Bryan ISD")
        self.assertEqual(s1.adopted_rate, Decimal("0.009469").quantize(Decimal("0.00000000")))

    def test_rate_produces_correct_tax_impact_math(self):
        """End-to-end regression guard for the /100 bug: a $200,000 taxable
        property at Brazos County's real $0.4197/$100 rate owes $839.40, not
        $83,940."""
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(FIXTURE_HTML),
        ):
            call_command("import_brazos_tax_rates")

        PropertyJurisdictionExemption.objects.create(
            account_number="000000010013",
            tax_year=2025,
            county="brazos",
            tax_unit_code="G1",
            tax_unit_name="Brazos County",
            exemption_code="",
            taxable_value=Decimal("200000"),
            assessed_value=Decimal("200000"),
        )

        result = calculate_tax_impact("000000010013", 2025, None, county="brazos")

        self.assertEqual(result.current_tax_owed, Decimal("839.40"))

    def test_a_page_headed_for_another_year_is_refused(self):
        rate = TaxUnitRate.objects.create(
            county="brazos", tax_year=2026, tax_unit_code="G1", adopted_rate=Decimal("0.005")
        )
        for dry_run in (False, True):
            with (
                self.subTest(dry_run=dry_run),
                patch("requests.get", return_value=_mock_response(FIXTURE_HTML)),
                self.assertRaises(RatesNotShown) as raised,
            ):
                call_command("import_brazos_tax_rates", year=2026, dry_run=dry_run)
            self.assertEqual(
                str(raised.exception),
                "BCAD's tax-rate page is headed 2025, not 2026. The rates stored for 2026 are "
                "unchanged. Without --year, the command stores the page's rates for 2025.",
            )
            stored = TaxUnitRate.objects.get()
            self.assertEqual((stored.pk, stored.adopted_rate), (rate.pk, Decimal("0.005")))
            operation = ImportOperation.objects.get(evidence__dry_run=dry_run)
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.warnings, [])
            self.assertEqual(
                (operation.evidence["source_year"], operation.evidence["target_year"]),
                (2025, 2026),
            )
            self.assertEqual("sources" in operation.evidence, not dry_run)
            self.assertNotIn("committed", operation.evidence)
            self.assertNotIn("rows_parsed", operation.evidence)

    def test_a_failed_download_is_told_from_a_year_that_is_not_shown(self):
        answers = (requests.ConnectionError("down"), _mock_response("<p>Closed</p>"))
        for answer in answers:
            with (
                self.subTest(answer=answer),
                patch("requests.get", side_effect=[answer]),
                self.assertRaises(CommandError) as raised,
            ):
                call_command("import_brazos_tax_rates", year=2026)
            self.assertNotIsInstance(raised.exception, RatesNotShown)

    def test_the_year_of_the_heading_may_be_given(self):
        with patch("requests.get", return_value=_mock_response(FIXTURE_HTML)):
            call_command("import_brazos_tax_rates", year=2025)

        self.assertEqual(self.stored_years(), [2025, 2025])

    def test_a_heading_without_a_year_needs_the_option(self):
        page = FIXTURE_HTML.replace("2025 TAX RATES", "TAX RATES")
        with patch("requests.get", return_value=_mock_response(page)):
            with self.assertRaisesMessage(CommandError, "Pass --year YYYY."):
                call_command("import_brazos_tax_rates")
            self.assertEqual(self.stored_years(), [])
            call_command("import_brazos_tax_rates", year=2026)

        self.assertEqual(self.stored_years(), [2026, 2026])

    @staticmethod
    def stored_years() -> list[int]:
        rates = TaxUnitRate.objects.filter(county="brazos")
        return list(rates.values_list("tax_year", flat=True))

    def test_dry_run_writes_nothing(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(FIXTURE_HTML),
        ):
            call_command("import_brazos_tax_rates", "--dry-run")

        self.assertEqual(TaxUnitRate.objects.count(), 0)

    def test_rerunning_updates_rather_than_duplicates(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(FIXTURE_HTML),
        ):
            call_command("import_brazos_tax_rates")
            call_command("import_brazos_tax_rates")

        self.assertEqual(TaxUnitRate.objects.filter(county="brazos").count(), 2)

    def test_does_not_touch_harris_rows_with_same_code(self):
        TaxUnitRate.objects.create(
            tax_year=2025,
            tax_unit_code="G1",
            county="harris",
            tax_unit_name="A Harris unit that happens to share a code",
            adopted_rate=Decimal("0.010000"),
        )
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(FIXTURE_HTML),
        ):
            call_command("import_brazos_tax_rates")

        harris_row = TaxUnitRate.objects.get(county="harris", tax_unit_code="G1", tax_year=2025)
        self.assertEqual(
            harris_row.adopted_rate, Decimal("0.010000").quantize(Decimal("0.00000000"))
        )
        brazos_row = TaxUnitRate.objects.get(county="brazos", tax_unit_code="G1", tax_year=2025)
        self.assertNotEqual(harris_row.adopted_rate, brazos_row.adopted_rate)

    def test_raises_when_no_table_found(self):
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response("<html><body>No table here.</body></html>"),
        ):
            with self.assertRaises(CommandError):
                call_command("import_brazos_tax_rates")

    def test_raises_when_no_row_names_a_unit(self):
        html = FIXTURE_HTML.replace(" – ", " ")
        with (
            patch(
                "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
                return_value=_mock_response(html),
            ),
            self.assertRaisesMessage(CommandError, "No jurisdiction rows parsed"),
        ):
            call_command("import_brazos_tax_rates")

    def test_raises_when_year_undetectable_and_not_provided(self):
        html = FIXTURE_HTML.replace("2025 TAX RATES", "TAX RATES")
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(html),
        ):
            with self.assertRaises(CommandError):
                call_command("import_brazos_tax_rates")

    def test_dry_run_does_not_write_retained_html_to_disk(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            with self.settings(BCAD_DOWNLOAD_DIR=tmp):
                with patch(
                    "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
                    return_value=_mock_response(FIXTURE_HTML),
                ):
                    call_command("import_brazos_tax_rates", "--dry-run")
                self.assertFalse((Path(tmp) / "adopted-tax-rates.html").exists())

    def test_rejects_negative_or_out_of_range_tax_rate(self):
        for bad_rate in ("$-0.10", "$100.00", "$NaN"):
            html = FIXTURE_HTML.replace("$0.419700", bad_rate)
            with patch(
                "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
                return_value=_mock_response(html),
            ):
                with self.assertRaises(CommandError):
                    call_command("import_brazos_tax_rates")


class RateNotAdoptedYetTests(TestCase):
    """BCAD publishes 0 until a unit adopts its rate. It is stored as no rate (ADR-0019, #474)."""

    NOT_ADOPTED = FIXTURE_HTML.replace("$0.419700", "$0.000000")
    WARNING = "No adopted 2025 rate yet (published as 0) for: G1 (Brazos County)"

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(BCAD_DOWNLOAD_DIR=root))

    def import_rates(self, html: str, *flags: str) -> tuple[ImportOperation, str]:
        output = StringIO()
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(html),
        ):
            call_command("import_brazos_tax_rates", *flags, stdout=output)
        return ImportOperation.objects.latest("started_at"), output.getvalue()

    def rates(self) -> set[tuple[str, int, str]]:
        return set(TaxUnitRate.objects.values_list("county", "tax_year", "tax_unit_code"))

    def test_the_unit_gets_no_row_and_the_others_load(self):
        operation, output = self.import_rates(self.NOT_ADOPTED)

        self.assertEqual(self.rates(), {("brazos", 2025, "S1")})
        self.assertIn(self.WARNING, output)
        self.assertEqual(operation.warnings, [self.WARNING])
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.evidence["rows_parsed"], 2)
        self.assertEqual(operation.evidence["rows_upserted"], 1)

    def test_a_later_page_with_0_removes_only_the_rate_of_that_unit_and_year(self):
        for county, year, code in (
            ("harris", 2025, "G1"),
            ("brazos", 2024, "G1"),
            ("brazos", 2025, "NOT-ON-THE-PAGE"),
        ):
            TaxUnitRate.objects.create(
                county=county, tax_year=year, tax_unit_code=code, adopted_rate=Decimal("0.01")
            )
        kept = self.rates()
        self.import_rates(FIXTURE_HTML)
        self.assertEqual(self.rates(), kept | {("brazos", 2025, "G1"), ("brazos", 2025, "S1")})

        self.import_rates(self.NOT_ADOPTED)

        self.assertEqual(self.rates(), kept | {("brazos", 2025, "S1")})

    def test_a_dry_run_names_the_unit_and_changes_nothing(self):
        self.import_rates(FIXTURE_HTML)
        before = list(TaxUnitRate.objects.values())

        operation, output = self.import_rates(self.NOT_ADOPTED, "--dry-run")

        self.assertIn(self.WARNING, output)
        self.assertNotIn("[dry-run] 2025 G1", output)
        self.assertEqual(operation.warnings, [self.WARNING])
        self.assertEqual(list(TaxUnitRate.objects.values()), before)

    @staticmethod
    def page(*rows: tuple[str, str]) -> str:
        """The page with a row for each unit and its published rate, in this order."""
        start, end = FIXTURE_HTML.split("<tr><td>G1")[0], "</table></body></html>"
        cells = "<td>$0.000000</td><td>$0.000000</td>"
        return start + "".join(f"<tr><td>{u}</td>{cells}<td>{r}</td></tr>" for u, r in rows) + end

    G1_RATE = ("G1 – Brazos County", "$0.419700")
    G1_ZERO = ("G1 – Brazos County", "$0.000000")
    G1_ZERO_RENAMED = ("G1 – Brazos County Road", "$0.000000")
    S1_RATE = ("S1 – Bryan ISD", "$0.946900")
    S1_ZERO = ("S1 – Bryan ISD", "$0.000000")

    def test_a_unit_with_a_rate_and_with_0_has_adopted_its_rate(self):
        """#677: the order of its rows, and the name in the row with 0, do not matter."""
        for rows in (
            (self.G1_RATE, self.G1_ZERO),
            (self.G1_ZERO, self.G1_RATE),
            (self.G1_ZERO, self.G1_RATE, self.G1_ZERO),
            (self.G1_RATE, self.G1_ZERO_RENAMED),
        ):
            with self.subTest(rows=rows):
                TaxUnitRate.objects.all().delete()
                operation, output = self.import_rates(self.page(*rows))

                self.assertNotIn("No adopted", output)
                self.assertEqual((operation.warnings, operation.status), ([], "completed"))
                stored = TaxUnitRate.objects.get()
                self.assertEqual(
                    (stored.tax_unit_code, stored.tax_unit_name, stored.adopted_rate),
                    ("G1", "Brazos County", Decimal("0.004197")),
                )

    def test_only_the_unit_without_any_rate_is_named_and_loses_its_row(self):
        self.import_rates(FIXTURE_HTML)
        g1 = TaxUnitRate.objects.get(tax_unit_code="G1")
        raised = ("G1 – Brazos County", "$0.500000")

        operation, output = self.import_rates(self.page(raised, self.G1_ZERO, self.S1_ZERO))

        warning = "No adopted 2025 rate yet (published as 0) for: S1 (Bryan ISD)"
        self.assertIn(warning, output)
        self.assertEqual(operation.warnings, [warning])
        stored = TaxUnitRate.objects.get()
        self.assertEqual((stored.pk, stored.adopted_rate), (g1.pk, Decimal("0.005")))

    def test_a_dry_run_prints_the_rate_of_such_a_unit_without_a_warning(self):
        self.import_rates(FIXTURE_HTML)
        before = list(TaxUnitRate.objects.values())

        operation, output = self.import_rates(self.page(self.G1_RATE, self.G1_ZERO), "--dry-run")

        self.assertIn("[dry-run] 2025 G1 (Brazos County): 0.004197", output)
        self.assertNotIn("No adopted", output)
        self.assertEqual(operation.warnings, [])
        self.assertEqual(list(TaxUnitRate.objects.values()), before)

    def test_two_rows_with_0_name_the_unit_once(self):
        operation, _ = self.import_rates(self.page(self.G1_ZERO, self.G1_ZERO))

        self.assertEqual(operation.warnings, [self.WARNING])
        self.assertEqual(self.rates(), set())

    def test_the_rows_read_still_count_a_rate_and_a_0_of_one_unit(self):
        operation, _ = self.import_rates(self.page(self.G1_RATE, self.G1_ZERO, self.S1_RATE))

        self.assertEqual(operation.evidence["rows_parsed"], 3)
        self.assertEqual(operation.evidence["rows_upserted"], 2)

    def test_a_year_in_which_no_unit_has_adopted_a_rate_is_valid(self):
        page = self.NOT_ADOPTED.replace("$0.946900", "$0.000000")

        operation, output = self.import_rates(page)

        self.assertEqual(self.rates(), set())
        self.assertEqual(operation.warnings, [f"{self.WARNING}, S1 (Bryan ISD)"])
        self.assertIn("Upserted 0 Brazos tax-unit rate rows for 2025", output)

    def test_a_home_in_the_unit_has_an_unknown_tax_and_not_0(self):
        home = "000000010013"
        for code, name in (("G1", "Brazos County"), ("S1", "Bryan ISD")):
            PropertyJurisdictionExemption.objects.create(
                account_number=home,
                tax_year=2025,
                county="brazos",
                tax_unit_code=code,
                tax_unit_name=name,
                exemption_code="",
                taxable_value=Decimal("200000"),
            )

        self.import_rates(self.NOT_ADOPTED)

        tax = calculate_tax_impact(home, 2025, None, county="brazos")
        [unit] = [row for row in tax.per_unit_breakdown if row["tax_unit_code"] == "G1"]
        self.assertEqual(unit["warning"], "Missing tax-unit rate")
        self.assertIsNone(unit["current_tax_amount"])
        self.assertEqual(
            BrazosActiveSnapshotReadiness().tax_input_gaps([home], tax_year=2025),
            {home: "Adopted 2025 rate unavailable for taxing unit G1 (Brazos County)"},
        )


class LostTaxRateSessionTests(LostSessionAssertions):
    def test_an_import_whose_session_ends_after_its_commit_stores_its_ending(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(BCAD_DOWNLOAD_DIR=root))
        with (
            patch(
                "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
                return_value=_mock_response(FIXTURE_HTML),
            ),
            self.assertLogs(LOGGER, "WARNING") as logged,
            session_ends_before(LOCK_CHECK),
        ):
            call_command("import_brazos_tax_rates", stdout=StringIO())

        self.assertEqual([record.getMessage() for record in logged.records], [WARNING])
        self.assertEqual(TaxUnitRate.objects.filter(county="brazos").count(), 2)
        operation = ImportOperation.objects.get(intent="tax_rates")
        self.assert_ended(operation, "completed_with_warnings")
        self.assertEqual(operation.evidence["source_year"], 2025)
        self.assertEqual(len(operation.evidence["sources"]), 1)
        self.assert_recovery_required(operation)


class RatesImportFilesTests(EnrichmentTestCase):
    """What a rates import leaves in the download folder, and what later imports start from."""

    def import_rates(self, html: str = FIXTURE_HTML, *flags: str) -> None:
        with patch(
            "counties.brazos.management.commands.import_brazos_tax_rates.requests.get",
            return_value=_mock_response(html),
        ):
            call_command("import_brazos_tax_rates", *flags, stdout=StringIO())

    def test_an_import_keeps_only_its_page_and_no_cleanup_removes_it(self):
        self.stage_gis(OLDER_PARCELS)
        self.import_rates()
        loaded = ImportOperation.objects.get(intent="tax_rates")
        no_table = "<html><body>No table here.</body></html>"
        with self.assertRaisesMessage(CommandError, "No <table> found"):
            self.import_rates(no_table)
        failed = ImportOperation.objects.get(intent="tax_rates", status="failed")
        copies = [self.downloads / ".imports" / str(self.apply().pk) for _ in range(2)]

        self.clean_up_91_days_later()

        self.assertEqual([copy.exists() for copy in copies], [False, True])
        for operation, html in ((loaded, FIXTURE_HTML), (failed, no_table)):
            with self.subTest(operation.status):
                page = self.downloads / ".imports" / str(operation.pk) / "adopted-tax-rates.html"
                self.assertEqual(self.files_kept_by(operation), {str(page): html.encode()})
                self.assertEqual(
                    [source["path"] for source in operation.evidence["sources"]], [str(page)]
                )

    def test_a_dry_run_leaves_nothing(self):
        self.import_rates(FIXTURE_HTML, "--dry-run")

        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_a_rejected_export_is_not_loaded_after_a_rates_import(self):
        archive = self.downloads / certified_archive_name(YEAR)
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        newer = archive.read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        first = self.publish("load_brazos_cad")
        self.publish_home_that_imports_lose()  # so the next export waits for review
        with self.portal(CAD_LINK, newer):
            self.run_command("load_brazos_cad", "--year", str(YEAR), "--force", download=True)
        rejected = ImportCandidate.objects.latest("created_at")
        self.assertEqual(rejected.state, "awaiting_review")
        self.import_rates()
        self._review(rejected, "rejected")
        PropertyAccount.objects.update(assessed_value=None)

        published = self.publish("load_brazos_cad")

        self.assertNotIn(published.pk, (first.pk, rejected.pk))
        account = PropertyAccount.objects.get(prop_id=PROP_ID, tax_year=YEAR)
        self.assertEqual(account.assessed_value, OLDER_VALUE)
        self.assertEqual(
            published.operation.evidence["reused_from"][str(self.downloads)],
            str(first.operation_id),
        )

    def test_an_enrichment_after_a_rates_import_uses_the_newer_download(self):
        self.stage_gis(NEWER_PARCELS, newer=True)
        newer = self.gis_archive.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        with self.portal(GIS_LINK, newer):
            forced = self.apply("--force", download=True)
        self.import_rates()
        PropertyAccount.objects.update(longitude=None)

        operation = self.apply()

        self.assertEqual(self.longitude(self.TARGET), NEWER_LONGITUDE)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(operation.evidence["reused_from"][str(self.downloads)], str(forced.pk))
