"""What the history import does with a year that it had loaded, and with the cap signal (#618)."""

from __future__ import annotations

from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaHistoricalCoverage
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import (
    COMP_PROPS,
    PROP,
    YEAR,
    edit_member,
    entity_info_line,
    write_cad_archive,
)
from counties.brazoria.tests.test_offered_files import ROLL, FakeBcad, malformed_link
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

OTHER = COMP_PROPS[0]
ENTITIES = "APPRAISAL_ENTITY_INFO.TXT"


class HistoryYearTests(TestCase):
    setUp = cad.BrazoriaCadImportTests.setUp

    def stage(self, year: int, *rows: str, assessed: int = 300000) -> None:
        """The year's roll, with ``rows`` added to its entity file."""
        roll = self.downloads / f"brazoria_certified_{year}.zip"
        write_cad_archive(roll, year=year, assessed=assessed)
        edit_member(roll, ENTITIES, lambda lines: [*lines, *rows])

    def run_import(self, first: int, last: int, *flags: str) -> ImportOperation:
        self.printed = StringIO()
        call_command(
            "import_brazoria_assessment_history",
            *("--start-year", str(first), "--end-year", str(last), "--all-accounts", *flags),
            stdout=self.printed,
        )
        return ImportOperation.objects.latest("started_at")

    def values(self, year: int) -> list[Decimal | None]:
        rows = AssessmentHistory.objects.filter(county="brazoria", tax_year=year)
        return list(rows.order_by("account_number").values_list("assessed_value", flat=True))

    def coverage(self, year: int) -> tuple[str, str]:
        row = BrazoriaHistoricalCoverage.objects.get(tax_year=year)
        return row.status, row.failure_category

    def test_a_year_that_is_now_refused_loses_its_rows_and_the_next_one_is_loaded(self):
        self.stage(YEAR - 1)
        self.run_import(YEAR - 1, YEAR - 1, "--skip-download")
        self.assertEqual(self.coverage(YEAR - 1), ("available", ""))
        self.assertEqual(self.values(YEAR - 1), [300000])

        self.stage(YEAR - 1, entity_info_line(OTHER, YEAR - 2), assessed=310000)
        self.stage(YEAR, assessed=320000)
        operation = self.run_import(YEAR - 1, YEAR, "--skip-download")

        mismatch = "entity_info_year_mismatch"
        self.assertEqual(self.coverage(YEAR - 1), ("unavailable", mismatch))
        self.assertEqual(self.values(YEAR - 1), [])
        self.assertEqual(operation.warnings, [f"History {YEAR - 1}: {mismatch}"])
        self.assertEqual(self.coverage(YEAR), ("available", ""))
        self.assertEqual(self.values(YEAR), [320000])

    def test_a_year_whose_download_fails_keeps_its_rows(self):
        bcad = FakeBcad(self.root)
        bcad.offer_roll()
        with patch("counties.brazoria.portal.requests.get", side_effect=bcad.get):
            self.run_import(YEAR, YEAR)
            self.assertEqual(self.coverage(YEAR), ("available", ""))

            bcad.offer_roll(padding=100, assessed=310000)
            bcad.requested.clear()
            bcad.failures[ROLL] = requests.ConnectionError("down")
            operation = self.run_import(YEAR, YEAR, "--force")

        self.assertEqual(bcad.downloads, [ROLL])
        self.assertEqual(self.values(YEAR), [300000])
        self.assertEqual(self.coverage(YEAR), ("available", ""))
        self.assertEqual(
            operation.warnings, [f"History {YEAR}: source_download_failed (kept the earlier load)"]
        )

    def test_a_malformed_roll_link_keeps_the_years_that_were_loaded(self):
        bcad = FakeBcad(self.root)
        bcad.offer_roll()
        with patch("counties.brazoria.portal.requests.get", side_effect=bcad.get):
            self.run_import(YEAR, YEAR)
            bcad.malformed = ("Certified Roll Data",)

            operation = self.run_import(YEAR - 1, YEAR)
            with self.assertRaises(CommandError) as raised:
                call_command("import_brazoria_assessment_history", stdout=StringIO())

        self.assertIn(
            f"BCAD source listing failed; recorded the failure for {YEAR - 1}-{YEAR}: "
            + malformed_link("Certified Roll Data"),
            self.printed.getvalue(),
        )
        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(self.coverage(YEAR - 1), ("unavailable", "source_listing_failed"))
        self.assertEqual(self.coverage(YEAR), ("available", ""))
        self.assertEqual(self.values(YEAR), [300000])
        self.assertTrue(
            str(raised.exception).startswith("Could not list BCAD history sources to determine")
        )

    def test_a_cap_is_an_appraised_value_above_the_assessed_one(self):
        capped = entity_info_line(OTHER, market=350000, appraised=340000, assessed=300000)
        self.stage(YEAR, capped)

        self.run_import(YEAR, YEAR, "--skip-download")

        rows = AssessmentHistory.objects.filter(county="brazoria", tax_year=YEAR)
        self.assertEqual(
            dict(rows.values_list("account_number", "cap_account")), {PROP: "", OTHER: "Y"}
        )
