"""Which of BCAD's tax-rate workbooks the import reads, and which it refuses (#612, #629)."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.portal import HOME_URL, RATES_HISTORICAL_URL
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import write_xlsx_bytes
from counties.common.models import ImportOperation
from counties.common.tax_models import TaxUnitRate

URL = "https://example.test/rates.xlsx"


def workbook(*headings: str) -> bytes:
    """A workbook with these rate columns: the first has the rate 0.1, the second 0.2."""
    rates = [(index + 1) / 10 for index in range(len(headings))]
    return write_xlsx_bytes([["CODE", "TAX ENTITY", *headings], ["GBC", "Brazoria County", *rates]])


class TaxRateWorkbookTests(TestCase):
    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.link = "2026 rates"
        self.content = b""
        patcher = patch("counties.brazoria.portal.requests.get", side_effect=self.get)
        patcher.start()
        self.addCleanup(patcher.stop)
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2026, tax_unit_code="OLD", adopted_rate="0.01"
        )

    def get(self, url: str, **options: object) -> requests.Response:
        response = requests.Response()
        response.status_code, response.url = 200, url
        response._content = self.content
        if url != URL:
            menu = '<a href="/2026-tax-rates/">2026 Tax Rates</a>'
            listed = url not in {HOME_URL, RATES_HISTORICAL_URL}
            link = f'<a href="{URL}">{self.link}</a>' if listed else ""
            response._content = (menu + link).encode()
        return response

    def run_import(self, *flags: str) -> ImportOperation:
        call_command("import_brazoria_tax_rates", *flags, stdout=StringIO())
        return ImportOperation.objects.latest("started_at")

    def rates(self) -> dict[str, str]:
        rows = TaxUnitRate.objects.filter(county="brazoria", tax_year=2026)
        return {row.tax_unit_code: str(row.adopted_rate.normalize()) for row in rows}

    def assert_refused(self, message: str, *flags: str) -> None:
        """The import fails with ``message``, and so does its dry run. The stored rates stay."""
        for run in ((*flags, "--dry-run"), flags):
            with self.subTest(run):
                with self.assertRaises(CommandError) as raised:
                    self.run_import(*run)
                self.assertEqual(str(raised.exception), message)
                operation = ImportOperation.objects.latest("started_at")
                self.assertEqual((operation.status, operation.errors), ("failed", [message]))
                self.assertNotIn("committed", operation.evidence)
                self.assertEqual("sources" in operation.evidence, "--dry-run" not in run)
                self.assertEqual(self.rates(), {"OLD": "0.01"})

    def no_column(self, *headings: str) -> str:
        named = ", ".join(f"'{heading}'" for heading in headings)
        return (
            f"BCAD's tax-rate workbook {URL} does not have one rate column for 2026. Its rate "
            f"headings: {named}. The rates stored for 2026 are unchanged."
        )

    def test_a_workbook_without_one_column_for_the_year_is_refused(self):
        for headings in (
            ("2024 TAX RATE",),
            ("TAX RATE",),
            ("26 TAX RATE",),
            ("12026 TAX RATE",),
            ("20260 TAX RATE",),
            ("2025-2026 TAX RATE",),
            ("2024 TAX RATE", "2025 TAX RATE"),
            ("2026 TAX RATE", "2026 TAX RATE"),
        ):
            self.content = workbook(*headings)
            self.assert_refused(self.no_column(*headings), "--year", "2026", "--url", URL)

    def test_a_link_with_the_wrong_year_is_refused(self):
        self.content = workbook("2025 TAX RATE")
        for flags in ((), ("--year", "2026")):
            self.assert_refused(self.no_column("2025 TAX RATE"), *flags)

    def test_the_column_of_the_year_is_read(self):
        for headings, rate in (
            (("2026 TAX RATE",), "0.001"),
            (("2026 Tax Rate ",), "0.001"),
            (("2025 TAX RATE", "2026 TAX RATE"), "0.002"),
            (("2026 TAX RATE", "2025 TAX RATE"), "0.001"),
        ):
            with self.subTest(headings):
                TaxUnitRate.objects.all().delete()
                self.content = workbook(*headings)
                operation = self.run_import("--year", "2026", "--url", URL)
                self.assertTrue(operation.evidence["committed"])
                self.assertEqual(self.rates(), {"GBC": rate})

    def test_a_workbook_without_a_rate_heading_keeps_its_message(self):
        self.content = workbook("2026 RATE")
        self.assert_refused(
            "BCAD tax-rate workbook has no TAX RATE header.", "--year", "2026", "--url", URL
        )

    def test_an_old_xls_file_is_named_as_the_reason(self):
        self.content = bytes.fromhex("D0CF11E0A1B11AE1") + b"the rest of the file"
        message = (
            f"BCAD's tax-rate workbook {URL} is in the old .xls format, which the import cannot "
            "read. The rates stored for 2026 are unchanged."
        )
        for flags in (("--year", "2026"), ("--year", "2026", "--url", URL)):
            self.assert_refused(message, *flags)

    def test_another_file_that_is_no_workbook_keeps_its_message(self):
        self.content = b"<html>Not found</html>"
        self.assert_refused(
            "Could not read BCAD tax-rate workbook: Workbook is not a valid xlsx file: File is "
            "not a zip file",
            "--year",
            "2026",
            "--url",
            URL,
        )
