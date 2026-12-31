from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaPropertySnapshot, SnapshotOutcome
from counties.brazoria.portal import (
    HOME_URL,
    RATES_HISTORICAL_URL,
    PCloudFile,
)
from counties.brazoria.source_check import run_source_check
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import YEAR, write_xlsx_bytes
from counties.brazoria.tests.test_offered_files import SEPTEMBER, FakeBcad, malformed_link
from counties.brazoria.tests.test_portal import offered_names
from counties.common.models import ImportCandidate, ImportOperation

CURRENT_URL = f"{HOME_URL}{YEAR}-tax-rates/"


@contextmanager
def offers(rolls, parcel, rates) -> Iterator[None]:
    """BCAD's downloads page answers, and lists these files."""
    module = "counties.brazoria.source_check"
    with (
        patch(f"{module}.requests.get"),
        patch(f"{module}.offered_certified_rolls", return_value=rolls),
        patch(f"{module}.offered_parcel_layer", return_value=parcel),
        patch(f"{module}.offered_rate_workbooks", return_value=(rates, [])),
    ):
        yield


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
            evidence={
                "sources": [{"path": str(rates)}],
                "committed": True,
                "target_year": 2025,
            },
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
                offers(rolls, parcel, {2025: ["https://example.test/rates.xlsx"]}),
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
                offers(offered, parcel, {2025: ["https://example.test/rates.xlsx"]}),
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
            with (
                patch(
                    "counties.brazoria.source_check.requests.get",
                    side_effect=requests.ConnectionError("page unavailable"),
                ),
                patch(
                    "counties.brazoria.source_check.requests.head",
                    side_effect=requests.ConnectionError("page unavailable"),
                ),
            ):
                operation = run_source_check(origin="test")
        self.assertIn("downloads page could not be checked", " ".join(operation.warnings))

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
                offers(rolls, parcel, {2025: ["https://example.test/rates.xlsx"]}),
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


@dataclass
class FakeBcadWithRates(FakeBcad):
    """BCAD with its rate pages too. A failure of ``rates`` meets each of them."""

    workbooks: dict[int, bytes] = field(default_factory=dict)

    def offer_rates(self, year: int, rate: float, *units: str) -> None:
        rows: list[list[object]] = [["CODE", "TAX ENTITY", f"{year} TAX RATE"]]
        rows += [[code, code, rate] for code in ("GBC", *units)]
        self.workbooks[year] = write_xlsx_bytes(rows)

    def get(self, url: str, **options: object) -> requests.Response:
        year = self._workbook_year(url)
        if year is None and url not in {HOME_URL, CURRENT_URL, RATES_HISTORICAL_URL}:
            return super().get(url, **options)
        failure = self.failures.get("rates")
        if isinstance(failure, Exception):
            raise failure
        links = f'<a href="/{YEAR}-tax-rates/">{YEAR} Tax Rates</a>'
        links += "".join(f'<a href="/{y}-rates.xlsx">{y} rates</a>' for y in self.workbooks)
        response = requests.Response()
        response.status_code, response.url = 200, url
        response.raw = BytesIO(links.encode() if year is None else self.workbooks[year])
        return response

    def head(self, url: str, **options: object) -> requests.Response:
        year = self._workbook_year(url)
        assert year is not None, url
        response = requests.Response()
        response.status_code, response.url = 200, url
        response.headers["Content-Length"] = str(len(self.workbooks[year]))
        return response

    @staticmethod
    def _workbook_year(url: str) -> int | None:
        name = url.rsplit("/", 1)[-1]
        return int(name[:4]) if name.endswith("-rates.xlsx") else None


class EachSourceTests(TestCase):
    """The check asks for each source on its own, and compares the stored rates' workbook (#611)."""

    _review_and_apply = cad.BrazoriaCadImportTests._review_and_apply

    ROLL = f"BCAD has posted the {YEAR + 1} certified roll"
    LAYER = "BCAD has posted another current parcel layer"
    WORKBOOK = f"BCAD has posted another {YEAR} tax-rate workbook"
    NO_PAGE = "BCAD's downloads page could not be checked: the request failed: "
    NO_ROLL = "BCAD's certified roll could not be checked: "
    NO_LAYER = "BCAD's parcel layer could not be checked: "
    NO_RATES = "BCAD's tax-rate workbooks could not be checked: "

    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.bcad = FakeBcadWithRates(self.root)
        self.bcad.offer_roll()
        self.bcad.offer_layer()
        self.bcad.offer_rates(YEAR, 0.26)
        for name in ("get", "head"):
            patcher = patch(f"requests.{name}", side_effect=getattr(self.bcad, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        call_command("refresh_brazoria_annual", "--year", str(YEAR), stdout=StringIO())
        self._review_and_apply(ImportCandidate.objects.get().pk)
        self.import_rates(YEAR)

    def import_rates(self, year: int, *flags: str) -> None:
        call_command("import_brazoria_tax_rates", "--year", str(year), *flags, stdout=StringIO())

    def offer_newer_files(self) -> None:
        self.bcad.offer(
            "CERT", f"{YEAR + 1}-07-23_{YEAR + 1}_BRAZORIA_COUNTY_CERTIFIED.zip", b"new", SEPTEMBER
        )
        self.bcad.offer_layer(modified=SEPTEMBER, padding=500)

    def assert_warnings(self, *starts: str) -> None:
        """The check gives exactly these warnings, in this order."""
        warnings = run_source_check(origin="test").warnings
        self.assertEqual(len(warnings), len(starts), warnings)
        for warning, start in zip(warnings, starts, strict=True):
            self.assertTrue(warning.startswith(start), warning)

    def test_unchanged_files_give_no_warning(self):
        self.assert_warnings()

    def test_one_source_that_fails_leaves_the_others_checked(self):
        self.offer_newer_files()
        self.bcad.offer_rates(YEAR, 0.26, "NEW")
        down = requests.ConnectionError("down")
        for failing, warnings in (
            ((), (self.ROLL, self.LAYER, self.WORKBOOK)),
            (("rates",), (self.ROLL, self.LAYER, self.NO_RATES)),
            (("folder PARCELS",), (self.ROLL, self.WORKBOOK, self.NO_LAYER)),
            (("folder CERT",), (self.LAYER, self.WORKBOOK, self.NO_ROLL)),
            (("page",), (self.WORKBOOK, self.NO_PAGE)),
            (("page", "rates"), (self.NO_PAGE, self.NO_RATES)),
        ):
            with self.subTest(failing):
                self.bcad.failures = dict.fromkeys(failing, down)
                self.assert_warnings(*warnings)

    def test_a_malformed_link_leaves_the_other_sources_checked(self):
        self.offer_newer_files()
        self.bcad.offer_rates(YEAR, 0.26, "NEW")
        for label, warnings in (
            (
                f"{YEAR} Certified Roll",
                (
                    self.LAYER,
                    self.WORKBOOK,
                    self.NO_ROLL + malformed_link(f"{YEAR} Certified Roll"),
                ),
            ),
            ("PARCELS", (self.ROLL, self.WORKBOOK, self.NO_LAYER + malformed_link("PARCELS"))),
            ("Maps", (self.ROLL, self.LAYER, self.WORKBOOK)),
        ):
            with self.subTest(label):
                self.bcad.malformed = (label,)
                self.assert_warnings(*warnings)

    def test_a_partial_snapshot_is_offered_the_parcel_layer_that_it_lacks(self):
        call_command("load_brazoria_cad", "--year", str(YEAR), stdout=StringIO())
        self.assertEqual(BrazoriaPropertySnapshot.objects.get(is_active=True).outcome, "partial")

        # The layer is the one that BCAD offered all along.
        self.assert_warnings(
            f"BCAD now offers a current parcel layer (PARCELS/PARCELS_W_OWNER.zip) for {YEAR}. "
            f"Load the parcel layer with: python manage.py load_brazoria_gis --year {YEAR} --force "
            "for an active Partial snapshot"
        )

    def test_a_later_import_of_another_year_does_not_count(self):
        self.bcad.offer_rates(YEAR - 1, 0.3, "OLD")
        self.import_rates(YEAR - 1)
        self.assert_warnings()

    def test_only_an_import_that_stored_the_rates_counts(self):
        good = self.bcad.workbooks[YEAR]
        self.bcad.workbooks[YEAR] = write_xlsx_bytes([["CODE", "TAX ENTITY"], ["GBC", "Brazoria"]])
        with self.assertRaisesMessage(CommandError, "no TAX RATE header"):
            self.import_rates(YEAR)
        self.assertNotEqual(len(self.bcad.workbooks[YEAR]), len(good))
        self.assert_warnings(self.WORKBOOK)

        self.bcad.offer_rates(YEAR, 0.26, "NEW")
        self.import_rates(YEAR, "--dry-run")
        self.assert_warnings(self.WORKBOOK)

        self.import_rates(YEAR)
        self.assert_warnings()

    def test_rates_of_other_years_only_leave_no_workbook_to_compare(self):
        ImportOperation.objects.filter(intent="tax_rates").delete()
        self.bcad.offer_rates(YEAR - 1, 0.3)
        self.import_rates(YEAR - 1)
        self.assert_warnings(
            f"BCAD's {YEAR} tax-rate workbook could not be compared with the published one: no "
            "workbook is recorded for it"
        )
