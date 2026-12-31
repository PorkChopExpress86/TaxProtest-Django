"""What the Brazoria history import stores of each year that it was asked for (#693)."""

from __future__ import annotations

import json
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import TestCase

from counties.brazoria.models import BrazoriaHistoricalCoverage
from counties.brazoria.tests import test_cad_import as cad
from counties.brazoria.tests.helpers import YEAR, write_cad_archive
from counties.brazoria.tests.test_offered_files import ROLL, FakeBcad
from counties.common.models import ImportOperation

HISTORY = "import_brazoria_assessment_history"


class BcadWithSeveralRolls(FakeBcad):
    """BCAD's folder of certified rolls, which also lists each name in ``others``."""

    others: tuple[str, ...] = ()

    def _listing(self, code: str) -> bytes:
        answer = json.loads(super()._listing(code))
        answer["metadata"]["contents"] += [
            {"name": name, "isfile": True, "fileid": number, "size": 1, "modified": ""}
            for number, name in enumerate(self.others, start=100)
        ]
        return json.dumps(answer).encode()


class YearOutcomeTests(TestCase):
    def setUp(self):
        cad.BrazoriaCadImportTests.setUp(self)
        self.bcad = BcadWithSeveralRolls(self.root)
        self.bcad.offer_roll()

    def run_history(self, first: int, last: int, *flags: str) -> ImportOperation:
        years = ("--start-year", str(first), "--end-year", str(last), "--all-accounts")
        with patch("counties.brazoria.portal.requests.get", side_effect=self.bcad.get):
            call_command(HISTORY, *years, *flags, stdout=StringIO())
        return ImportOperation.objects.latest("started_at")

    def assert_outcomes(self, operation: ImportOperation, *outcomes: str) -> None:
        """The outcomes of the years that end with ``YEAR``."""
        first = YEAR - len(outcomes) + 1
        self.assertEqual(
            operation.evidence["year_outcomes"],
            {str(year): outcome for year, outcome in enumerate(outcomes, start=first)},
        )

    def test_each_year_has_its_outcome_beside_the_unchanged_category(self):
        self.bcad.others = tuple(
            f"{YEAR - 1}_BRAZORIA_COUNTY_CERTIFIED{suffix}.zip" for suffix in ("", "_CORRECTED")
        )

        operation = self.run_history(YEAR - 2, YEAR)

        self.assert_outcomes(operation, "not_offered", "offered_several_times", "loaded")
        self.assertEqual(
            dict(BrazoriaHistoricalCoverage.objects.values_list("tax_year", "failure_category")),
            {YEAR - 2: "source_unavailable", YEAR - 1: "source_unavailable", YEAR: ""},
        )

    def test_a_failed_download_is_a_failure(self):
        self.bcad.failures[ROLL] = requests.ConnectionError("down")

        self.assert_outcomes(self.run_history(YEAR - 1, YEAR), "not_offered", "failed")

    def test_a_page_or_folder_that_cannot_be_read_offers_nothing_for_certain(self):
        for kind in ("page", "folder CERT"):
            with self.subTest(kind):
                self.bcad.failures = {kind: requests.ConnectionError("down")}

                self.assert_outcomes(self.run_history(YEAR - 1, YEAR), "failed", "failed")

    def test_files_that_are_not_on_the_disk_are_a_failure(self):
        """The stored category is that of a year that BCAD does not offer."""
        write_cad_archive(self.downloads / f"brazoria_certified_{YEAR}.zip")
        for flags, newest in (((), "loaded"), (("--skip-extract",), "failed")):
            with self.subTest(flags=flags):
                operation = self.run_history(YEAR - 1, YEAR, "--skip-download", *flags)

                self.assert_outcomes(operation, "failed", newest)
                unavailable = BrazoriaHistoricalCoverage.objects.get(tax_year=YEAR - 1)
                self.assertEqual(unavailable.failure_category, "source_unavailable")

    def test_years_that_the_import_did_not_reach_are_a_failure(self):
        command = f"counties.brazoria.management.commands.{HISTORY}.examine"
        with patch(command, side_effect=ValueError), self.assertRaises(ValueError):
            self.run_history(YEAR, YEAR + 1)

        operation = ImportOperation.objects.latest("started_at")
        self.assertEqual(
            operation.evidence["year_outcomes"], {str(YEAR): "failed", str(YEAR + 1): "failed"}
        )

    def test_a_dry_run_stores_no_outcome(self):
        self.assertNotIn("year_outcomes", self.run_history(YEAR - 1, YEAR, "--dry-run").evidence)
