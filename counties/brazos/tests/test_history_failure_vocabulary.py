"""The Brazos history failure-category vocabulary and the reasons users read (#228)."""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

from counties.brazos.models import HistoricalCoverageFailure
from counties.brazos.readiness import COVERAGE_REASONS

BRAZOS = Path(__file__).resolve().parents[1]

# The module that chooses the categories of a year it read, and the command, which chooses
# those of a source it could not obtain.
HISTORY_IMPORT = (
    BRAZOS / "history_year.py",
    BRAZOS / "management" / "commands" / "import_brazos_assessment_history.py",
)

# Stored in coverage rows and in Import operation warnings and evidence, so these
# exact bytes are a persisted contract (ADR-0024). Written out, not derived.
STORED_CATEGORIES = {
    "source_listing_failed",
    "source_unavailable",
    "source_download_failed",
    "source_extract_failed",
    "entity_info_missing",
    "entity_info_year_mismatch",
    "entity_info_truncated",
    "entity_info_read_failed",
    "entity_info_preflight_failed",
}


class HistoricalCoverageFailureTests(SimpleTestCase):
    def test_the_stored_categories_are_exactly_the_vocabulary(self):
        self.assertEqual(
            {category.value for category in HistoricalCoverageFailure}, STORED_CATEGORIES
        )

    def test_every_category_has_a_reason_that_does_not_repeat_it(self):
        self.assertEqual(set(COVERAGE_REASONS), set(HistoricalCoverageFailure))
        for category, reason in COVERAGE_REASONS.items():
            with self.subTest(category=category.value):
                self.assertTrue(reason.strip())
                self.assertNotIn(category.value, reason)

    def test_the_history_import_spells_no_stored_category_as_a_bare_literal(self):
        for path in HISTORY_IMPORT:
            with self.subTest(path.name):
                literals = [
                    node.value
                    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                    if isinstance(node, ast.Constant) and node.value in STORED_CATEGORIES
                ]

                self.assertEqual(literals, [])
