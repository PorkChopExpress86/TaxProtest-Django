from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.management.base import CommandError
from django.test import TestCase

from counties.brazoria.models import BrazoriaPropertySnapshot, SnapshotOutcome
from counties.brazoria.portal import PCloudFile
from counties.brazoria.source_check import run_source_check
from counties.brazoria.tests.test_portal import offered_names
from counties.common.models import ImportCandidate, ImportOperation


class BrazoriaSourceCheckTests(TestCase):
    def _publish_sources(self, downloads: Path) -> None:
        BrazoriaPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=2025,
        )
        cad = downloads / "cad.zip"
        gis = downloads / "gis.zip"
        rates = downloads / "rates.xlsx"
        for path in (cad, gis, rates):
            path.write_bytes(b"x")
        operation = ImportOperation.objects.create(county="brazoria", intent="annual")
        ImportCandidate.objects.create(
            operation=operation,
            county="brazoria",
            state="published",
            storage_schema="brazoria_candidate_done",
            sources=[
                {"path": str(cad), "stage": "cad"},
                {"path": str(gis), "stage": "gis"},
            ],
        )
        ImportOperation.objects.create(
            county="brazoria",
            intent="tax_rates",
            status="completed",
            evidence={"sources": [{"path": str(rates)}]},
        )

    def test_warns_about_newer_roll_and_changed_parcel_and_rate_workbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp)
            self._publish_sources(downloads)
            rolls = {
                2025: [
                    PCloudFile(
                        "2025-07-25_2025_BRAZORIA_COUNTY_CERTIFIED.zip",
                        1,
                        999,
                        "Fri, 26 Jul 2026 20:00:00 +0000",
                        "2025_CERTIFIED_ROLL",
                        "CERT",
                    )
                ],
                2026: [
                    PCloudFile(
                        "2026-07-23_2026_BRAZORIA_COUNTY_CERTIFIED.zip",
                        2,
                        1000,
                        "Thu, 23 Jul 2026 20:00:00 +0000",
                        "2026_CERTIFIED_ROLL",
                        "CERT",
                    )
                ],
            }
            parcel = PCloudFile(
                "PARCELS_W_OWNER.zip", 3, 50, "Thu, 27 Aug 2026 20:00:00 +0000", "", "PARCELS"
            )
            with (
                patch(
                    "counties.brazoria.source_check._fetch_offered",
                    return_value=(rolls, parcel, {2025: ["https://example.test/rates.xlsx"]}),
                ),
                patch(
                    "counties.brazoria.source_check.select_rate_workbook",
                    return_value=("https://example.test/rates.xlsx", 2025),
                ),
                patch("counties.brazoria.source_check.requests.head") as head,
            ):
                head.return_value.headers = {"Content-Length": "999"}
                head.return_value.raise_for_status.return_value = None
                operation = run_source_check(origin="test")
        warnings = " ".join(operation.warnings)
        self.assertIn("2026 certified roll", warnings)
        self.assertIn("2026-07-23_2026_BRAZORIA_COUNTY_CERTIFIED.zip", warnings)
        self.assertIn("another current parcel layer", warnings)
        self.assertIn("PARCELS_W_OWNER.zip", warnings)
        self.assertIn("another 2025 tax-rate workbook", warnings)
        self.assertIn("rates.xlsx", warnings)
        self.assertEqual(BrazoriaPropertySnapshot.objects.get().tax_year, 2025)

    def test_a_roll_exported_again_in_the_next_year_is_not_a_newer_roll(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._publish_sources(Path(tmp))
            offered = offered_names("2026-01-15_2025_BRAZORIA_COUNTY_CERTIFIED.zip")
            parcel = PCloudFile("PARCELS_W_OWNER.zip", 2, 1, "", "", "PARCELS")
            with (
                patch(
                    "counties.brazoria.source_check._fetch_offered",
                    return_value=(offered, parcel, {2025: ["https://example.test/rates.xlsx"]}),
                ),
                patch(
                    "counties.brazoria.source_check.select_rate_workbook",
                    return_value=("https://example.test/rates.xlsx", 2025),
                ),
                patch("counties.brazoria.source_check.requests.head") as head,
            ):
                head.return_value.headers = {"Content-Length": "1"}
                head.return_value.raise_for_status.return_value = None
                operation = run_source_check(origin="test")
        self.assertNotIn("2026 certified roll", " ".join(operation.warnings))

    def test_unreachable_public_downloads_becomes_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp)
            self._publish_sources(downloads)
            with patch(
                "counties.brazoria.source_check._fetch_offered",
                side_effect=CommandError("page unavailable"),
            ):
                operation = run_source_check(origin="test")
        self.assertIn("public downloads could not be checked", " ".join(operation.warnings))

    def test_no_warnings_when_offered_files_match_the_published_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp)
            self._publish_sources(downloads)
            cad = downloads / "cad.zip"
            size = cad.stat().st_size
            # The metadata timestamp must be no later than the kept file's mtime.
            from datetime import UTC, datetime
            from email.utils import format_datetime

            stamp = format_datetime(datetime.fromtimestamp(cad.stat().st_mtime + 1, tz=UTC))
            rolls = {2025: [PCloudFile("2025-roll.zip", 1, size, stamp, "2025", "CERT")]}
            parcel = PCloudFile("PARCELS_W_OWNER.zip", 2, size, stamp, "", "PARCELS")
            with (
                patch(
                    "counties.brazoria.source_check._fetch_offered",
                    return_value=(rolls, parcel, {2025: ["https://example.test/rates.xlsx"]}),
                ),
                patch(
                    "counties.brazoria.source_check.select_rate_workbook",
                    return_value=("https://example.test/rates.xlsx", 2025),
                ),
                patch("counties.brazoria.source_check.requests.head") as head,
            ):
                head.return_value.headers = {"Content-Length": str(size)}
                head.return_value.raise_for_status.return_value = None
                operation = run_source_check(origin="test")
        self.assertEqual(operation.warnings, [])
