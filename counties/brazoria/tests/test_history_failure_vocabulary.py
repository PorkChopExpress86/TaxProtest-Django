"""The Brazoria history failure-category vocabulary and the reasons users read."""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

from counties.brazoria.models import HistoricalCoverageFailure
from counties.brazoria.readiness import COVERAGE_REASONS

BRAZORIA = Path(__file__).resolve().parents[1]
HISTORY_IMPORT = (
    BRAZORIA / "history_year.py",
    BRAZORIA / "management" / "commands" / "import_brazoria_assessment_history.py",
)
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
