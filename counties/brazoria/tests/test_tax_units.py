from __future__ import annotations

from django.test import SimpleTestCase

from counties.brazoria.tax_units import non_levying_units


class NonLevyingUnitEvidenceTests(SimpleTestCase):
    def test_year_specific_will_not_collect_units(self):
        self.assertIn("M76", non_levying_units(2025))
        self.assertNotIn("M76", non_levying_units(2026))
        self.assertIn("NAV", non_levying_units(2025))
        self.assertIn("CAD", non_levying_units(2025))
