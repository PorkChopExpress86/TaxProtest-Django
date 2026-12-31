"""counties/common/contracts.py: the county-neutral record shapes."""

from __future__ import annotations

from dataclasses import fields
from inspect import getdoc

from django.test import SimpleTestCase

from counties.brazoria.adapter import adapter as brazoria_adapter
from counties.brazos.adapter import adapter as brazos_adapter
from counties.common.contracts import CountyAdapter, CountyProfile, ScoreComponent
from counties.harris.adapter import HARRIS_PROFILE
from counties.harris.adapter import adapter as harris_adapter


class ScoreComponentFromMappingTests(SimpleTestCase):
    def test_builds_from_a_similarity_module_component_dict(self):
        component = ScoreComponent.from_mapping(
            {
                "name": "living_area",
                "label": "Living Area",
                "weight": 24.0,
                "similarity": 0.917,
                "points": 22.0,
                "available": True,
            }
        )

        self.assertEqual(component.name, "living_area")
        self.assertEqual(component.label, "Living Area")
        self.assertEqual(component.weight, 24.0)
        self.assertEqual(component.similarity, 0.917)
        self.assertEqual(component.points, 22.0)

    def test_missing_similarity_and_points_default_to_none(self):
        # A factor neither property had data for: _component() in each
        # similarity module sets both to None when similarity is None.
        component = ScoreComponent.from_mapping(
            {
                "name": "stories",
                "label": "Stories",
                "weight": 4.0,
                "similarity": None,
                "points": None,
                "available": False,
            }
        )

        self.assertIsNone(component.similarity)
        self.assertIsNone(component.points)

    def test_ignores_extra_keys(self):
        # "available" is part of the raw dict but not part of ScoreComponent.
        component = ScoreComponent.from_mapping(
            {
                "name": "bedrooms",
                "label": "Bedrooms",
                "weight": 14.0,
                "similarity": 1.0,
                "points": 14.0,
                "available": True,
            }
        )

        self.assertFalse(hasattr(component, "available"))


class CountyProfileValueBasisTests(SimpleTestCase):
    def test_a_county_that_does_not_state_its_value_basis_cannot_be_built(self):
        stated = {f.name: getattr(HARRIS_PROFILE, f.name) for f in fields(CountyProfile)}
        stated.pop("value_basis", None)

        with self.assertRaisesRegex(TypeError, "missing 1 required .*'value_basis'"):
            CountyProfile(**stated)


class CountyAdapterCapabilityQuestionTests(SimpleTestCase):
    """A county answers "can this property do X, and why not?" one way: capabilities()."""

    def test_capabilities_is_the_only_capability_question(self):
        self.assertIn("capabilities", CountyAdapter.__abstractmethods__)
        self.assertFalse(hasattr(CountyAdapter, "unavailable_reason"))

    def test_every_county_answers_through_capabilities_alone(self):
        for adapter in (harris_adapter, brazos_adapter, brazoria_adapter):
            with self.subTest(county=adapter.profile.slug):
                self.assertFalse(hasattr(adapter, "unavailable_reason"))


class CountyAdapterSubjectLookupContractTests(SimpleTestCase):
    """get_subject answers None for a key that is absent and for one the county will not expose."""

    def test_subject_lookup_is_described_as_does_not_exist_or_is_not_eligible(self):
        description = " ".join(getdoc(CountyAdapter.get_subject).split())

        self.assertIn("does not exist or is not eligible", description)
