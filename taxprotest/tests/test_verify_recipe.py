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
#: The `seed-tax` values in a row's first cell. No other table in the recipe has any.
VALUES = re.compile(r"`(\d{6}(?: \d{6})+)`")


def recipe_rows() -> list[list[str]]:
    """The cells of every table row that gives `seed-tax` values, wherever it stands."""
    lines = [line.strip() for line in RECIPE.read_text(encoding="utf-8").splitlines()]
    assert HEADER in lines, f"{RECIPE.name} no longer has the columns this test reads"
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in lines
        if line.startswith("|") and VALUES.search(line)
    ]


def run_seed(name: str, **environment: str) -> None:
    with patch.dict(os.environ, environment), redirect_stdout(io.StringIO()):
        runpy.run_path(str(SKILL / "scripts" / name))


class TaxTableTests(TestCase):
    def report_row(self) -> dict[str, str]:
        response = self.client.get("/protest/HT0000000001/export/")
        self.assertEqual(response.status_code, 200)
        return next(csv.DictReader(io.StringIO(response.content.decode())))

    def test_the_row_without_values_gives_the_script_default(self):
        (values,) = [
            VALUES.findall(row[0]) for row in recipe_rows() if row[0].startswith("no values, or ")
        ]
        script = (SKILL / "scripts" / "verify.sh").read_text(encoding="utf-8")

        self.assertEqual(re.findall(r"values=\((\d[\d ]*)\)", script), values)

    def test_every_row_states_what_the_report_shows(self):
        run_seed("seed.py")
        rows = recipe_rows()
        self.assertTrue(rows)
        for command, current, median, savings, explanation in rows:
            with self.subTest(command), transaction.atomic():
                (values,) = VALUES.findall(command)
                self.assertTrue(explanation)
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
