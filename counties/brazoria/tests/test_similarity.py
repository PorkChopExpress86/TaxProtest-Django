from __future__ import annotations

from decimal import Decimal

from django.test import SimpleTestCase

from counties.brazoria.models import PropertyAccount
from counties.brazoria.similarity import ScoringFacts, _residential_mode, score_pair


def _facts(prop_id: str, **overrides) -> ScoringFacts:
    account = PropertyAccount(
        prop_id=prop_id,
        tax_year=2025,
        latitude=Decimal("29.17"),
        longitude=Decimal("-95.43"),
        living_area=Decimal("2000"),
        **overrides,
    )
    return ScoringFacts(
        account=account,
        improvement=None,
        building=None,
        features=[],
        acreage=0.25,
        stories=None,
    )


class LandOnlyModeTests(SimpleTestCase):
    def test_property_without_two_comparison_facts_is_land_mode(self):
        facts = _facts("000000010001", class_code="", year_built=None)
        self.assertFalse(_residential_mode(facts))

    def test_property_with_two_facts_is_residential_mode(self):
        facts = _facts("000000010001", class_code="4", year_built=1980)
        self.assertTrue(_residential_mode(facts))

    def test_land_mode_pair_scores_with_land_only_weights(self):
        target = _facts("000000010001", class_code="", year_built=None)
        candidate = _facts("000000010002", class_code="", year_built=None)
        result = score_pair(target, candidate, distance=0.5, max_distance_miles=10)
        names = {component["name"] for component in result["components"]}
        self.assertIn("land_size", names)
        self.assertNotIn("living_area", names)
