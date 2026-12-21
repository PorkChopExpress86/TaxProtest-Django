"""Guard: Harris completeness thresholds are fixed in code, never read from VALIDATE_* (ADR-0029).

It scans production source under ``counties/`` and ``taxprotest/``, tests excluded, for a
quoted name that starts with ``VALIDATE_``.
"""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]
VALIDATE_NAME = re.compile(r"""["']VALIDATE_\w*""")


class CompletenessThresholdsAreCodeTests(SimpleTestCase):
    def test_no_production_source_names_a_validate_environment_variable(self):
        offenders = [
            f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
            for package in ("counties", "taxprotest")
            for path in sorted((ROOT / package).rglob("*.py"))
            if "tests" not in path.relative_to(ROOT).parts
            for number, line in enumerate(path.read_text().splitlines(), start=1)
            if VALIDATE_NAME.search(line)
        ]

        self.assertEqual(offenders, [])
