from __future__ import annotations

import tempfile
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import (
    BrazoriaHistoricalCoverage,
    BrazoriaPropertySnapshot,
    HistoricalCoverageStatus,
    SnapshotOutcome,
)
from counties.brazoria.readiness import BrazoriaActiveSnapshotReadiness
from counties.brazoria.tests.helpers import PROP, write_cad_archive, write_xlsx_bytes
from counties.common.tax_models import AssessmentHistory, TaxUnitRate


class BrazoriaTaxRatesImportTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        override = self.settings(BRAZORIA_DOWNLOAD_DIR=str(self.root / "downloads"))
        override.enable()
        self.addCleanup(override.disable)

    def _workbook(self) -> bytes:
        return write_xlsx_bytes(
            [
                ["CODE", "OLD", "TAX ENTITY", "TAX ASSR-COL", "PHONE", "2026 TAX RATE", "HS"],
                ["GBC", 1, "Brazoria County", "Kristin", None, 0.260463, None],
                ["RDB", None, "Road & Bridge Fund", '"', None, 0.042068, 3000],
                ["NAV", None, "Port Freeport", '"', None, "Will not Collect", None],
                ["M38", None, "Brazoria County MUD #38", '"', None, "Will Not Collect", None],
            ]
        )

    def test_imports_rates_as_fractions_and_omits_will_not_collect_units(self):
        response = Mock(content=self._workbook())
        response.raise_for_status.return_value = None
        with patch(
            "counties.brazoria.portal.requests.get",
            return_value=response,
        ):
            call_command(
                "import_brazoria_tax_rates",
                "--year",
                "2026",
                "--url",
                "https://example.test/rates.xlsx",
                stdout=StringIO(),
            )
        gbc = TaxUnitRate.objects.get(county="brazoria", tax_year=2026, tax_unit_code="GBC")
        self.assertEqual(gbc.adopted_rate, Decimal("0.00260463"))
        self.assertEqual(gbc.tax_unit_name, "Brazoria County")
        self.assertFalse(
            TaxUnitRate.objects.filter(county="brazoria", tax_unit_code="NAV").exists()
        )
        self.assertFalse(
            TaxUnitRate.objects.filter(county="brazoria", tax_unit_code="M38").exists()
        )

    def test_invalid_rate_is_reported_with_its_code(self):
        content = write_xlsx_bytes(
            [
                ["CODE", "OLD", "TAX ENTITY", "TAX ASSR-COL", "PHONE", "2026 TAX RATE"],
                ["GBC", 1, "Brazoria County", "Kristin", None, 0.260463],
                ["BAD", None, "Bad Unit", '"', None, "not-a-rate"],
            ]
        )
        response = Mock(content=content)
        response.raise_for_status.return_value = None
        out = StringIO()
        with patch("counties.brazoria.portal.requests.get", return_value=response):
            call_command(
                "import_brazoria_tax_rates",
                "--year",
                "2026",
                "--url",
                "https://example.test/rates.xlsx",
                stdout=out,
            )
        self.assertIn("BAD", out.getvalue())

    def test_a_rate_out_of_range_stops_the_import_and_keeps_the_stored_rates(self):
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2026, tax_unit_code="GBC", adopted_rate="0.0026"
        )
        for rate, refused in (("-0.01", True), (100, True), (250, True), (99.9, False)):
            content = write_xlsx_bytes(
                [["CODE", "TAX ENTITY", "2026 TAX RATE"], ["GBC", "Brazoria County", rate]]
            )
            response = Mock(content=content)
            response.raise_for_status.return_value = None
            with (
                self.subTest(rate=rate),
                patch("counties.brazoria.portal.requests.get", return_value=response),
            ):
                flags = ("--year", "2026", "--url", "https://example.test/rates.xlsx")
                if refused:
                    with self.assertRaisesMessage(CommandError, "Out-of-range tax rate") as raised:
                        call_command("import_brazoria_tax_rates", *flags, stdout=StringIO())
                    self.assertTrue(str(raised.exception).endswith(" for GBC"))
                else:
                    call_command("import_brazoria_tax_rates", *flags, stdout=StringIO())
                (stored,) = TaxUnitRate.objects.filter(county="brazoria", tax_year=2026)
                self.assertEqual(stored.adopted_rate, Decimal("0.0026" if refused else "0.999"))

    def test_stale_rates_for_year_are_removed_and_dry_run_writes_nothing(self):
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2026, tax_unit_code="OLDUNIT", adopted_rate="0.01"
        )
        response = Mock(content=self._workbook())
        response.raise_for_status.return_value = None
        with patch(
            "counties.brazoria.portal.requests.get",
            return_value=response,
        ):
            call_command(
                "import_brazoria_tax_rates",
                "--year",
                "2026",
                "--dry-run",
                "--url",
                "https://example.test/rates.xlsx",
                stdout=StringIO(),
            )
        self.assertTrue(
            TaxUnitRate.objects.filter(
                county="brazoria", tax_year=2026, tax_unit_code="OLDUNIT"
            ).exists()
        )
        with patch(
            "counties.brazoria.portal.requests.get",
            return_value=response,
        ):
            call_command(
                "import_brazoria_tax_rates",
                "--year",
                "2026",
                "--url",
                "https://example.test/rates.xlsx",
                stdout=StringIO(),
            )
        self.assertFalse(
            TaxUnitRate.objects.filter(
                county="brazoria", tax_year=2026, tax_unit_code="OLDUNIT"
            ).exists()
        )


class BrazoriaHistoryImportTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.downloads = self.root / "downloads"
        self.extracted = self.root / "extracted"
        self.downloads.mkdir()
        self.extracted.mkdir()
        override = self.settings(
            BRAZORIA_DOWNLOAD_DIR=str(self.downloads),
            BRAZORIA_EXTRACT_DIR=str(self.extracted),
        )
        override.enable()
        self.addCleanup(override.disable)

    def test_imports_each_available_year_and_records_coverage(self):
        write_cad_archive(
            self.downloads / "brazoria_certified_2025.zip",
            year=2025,
            identities=(PROP,),
            assessed=250000,
        )
        write_cad_archive(
            self.downloads / "brazoria_certified_2026.zip",
            year=2026,
            identities=(PROP,),
            assessed=300000,
        )
        call_command(
            "import_brazoria_assessment_history",
            "--start-year",
            "2025",
            "--end-year",
            "2026",
            "--skip-download",
            "--all-accounts",
            stdout=StringIO(),
        )
        row25 = AssessmentHistory.objects.get(county="brazoria", account_number=PROP, tax_year=2025)
        row26 = AssessmentHistory.objects.get(county="brazoria", account_number=PROP, tax_year=2026)
        self.assertEqual(row25.assessed_value, Decimal("250000"))
        self.assertEqual(row26.assessed_value, Decimal("300000"))
        self.assertEqual(row26.market_value, Decimal("300000"))
        self.assertEqual(
            BrazoriaHistoricalCoverage.objects.get(tax_year=2025).status,
            HistoricalCoverageStatus.AVAILABLE,
        )
        self.assertEqual(
            BrazoriaHistoricalCoverage.objects.get(tax_year=2026).status,
            HistoricalCoverageStatus.AVAILABLE,
        )

    def test_missing_entity_info_year_is_unavailable_with_a_plain_reason(self):
        import zipfile

        archive = self.downloads / "brazoria_certified_2024.zip"
        write_cad_archive(archive, year=2024, identities=(PROP,))
        with (
            zipfile.ZipFile(archive) as source,
            zipfile.ZipFile(archive.with_suffix(".tmp"), "w") as target,
        ):
            for item in source.infolist():
                if "APPRAISAL_ENTITY_INFO.TXT" in item.filename:
                    continue
                target.writestr(item, source.read(item.filename))
        archive.with_suffix(".tmp").replace(archive)
        call_command(
            "import_brazoria_assessment_history",
            "--start-year",
            "2024",
            "--end-year",
            "2024",
            "--skip-download",
            "--all-accounts",
            stdout=StringIO(),
        )
        coverage = BrazoriaHistoricalCoverage.objects.get(tax_year=2024)
        self.assertEqual(coverage.status, HistoricalCoverageStatus.UNAVAILABLE)
        self.assertEqual(coverage.failure_category, "entity_info_missing")
        BrazoriaPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=2025,
        )
        row = next(
            row
            for row in BrazoriaActiveSnapshotReadiness().history_view(PROP)
            if row["tax_year"] == 2024
        )
        self.assertEqual(row["coverage_status"], "unavailable")
        self.assertEqual(
            row["coverage_reason"], "BCAD's certified records for this year could not be retrieved."
        )
