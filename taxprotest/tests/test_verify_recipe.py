"""The verify skill's tax table states what the seeded Harris report really shows.

An agent compares a changed page with that table, so a stale row reads as a bug in the change.
Each row is seeded by the skill's own scripts and read from the report's CSV.
"""

from __future__ import annotations

import csv
import io
import os
import re
import runpy
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

SKILL = Path(__file__).resolve().parents[2] / ".claude" / "skills" / "verify"
RECIPE = SKILL / "features" / "protest-report.md"
HEADER = "| `seed-tax` | Current tax | Tax at median | Savings | Cap explanation includes |"


def recipe_rows() -> list[list[str]]:
    """The cells of each row of the recipe's tax table."""
    lines = [line.strip() for line in RECIPE.read_text(encoding="utf-8").splitlines()]
    rows = []
    for line in lines[lines.index(HEADER) + 2 :]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def run_seed(name: str, **environment: str) -> None:
    with patch.dict(os.environ, environment), redirect_stdout(io.StringIO()):
        runpy.run_path(str(SKILL / "scripts" / name))


class TaxTableTests(TestCase):
    def report_row(self) -> dict[str, str]:
        response = self.client.get("/protest/HT0000000001/export/")
        self.assertEqual(response.status_code, 200)
        return next(csv.DictReader(io.StringIO(response.content.decode())))

    def test_every_row_states_what_the_report_shows(self):
        run_seed("seed.py")
        rows = recipe_rows()
        self.assertTrue(rows)
        for command, current, median, savings, explanation in rows:
            with self.subTest(command), transaction.atomic():
                (values,) = re.findall(r"`(\d[\d ]*)`", command)
                if "seed-history" in command:
                    run_seed("seed_history.py")
                run_seed("seed_tax.py", VERIFY_TAX_VALUES=values)

                report = self.report_row()

                self.assertEqual(
                    [
                        f"${float(report[column]):,.2f}" if report[column] else "Withheld"
                        for column in (
                            "current_tax_owed",
                            "median_tax_owed",
                            "estimated_tax_savings",
                        )
                    ],
                    [current, median, savings],
                )
                self.assertIn(explanation, report["cap_explanation"])
                # The next row starts from the seed alone.
                transaction.set_rollback(True)
