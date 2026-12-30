"""The readiness of one property agrees with the survey of all of them (#618)."""

from __future__ import annotations

from django.test import TestCase

from counties.brazoria.models import PropertyAccount, PropertyExtraFeature, PropertyImprovement
from counties.brazoria.readiness import BrazoriaActiveSnapshotReadiness
from counties.brazoria.tests.test_pages import (
    GOOD_HOMES,
    SUBJECT,
    seed_home,
    seed_report_ready,
    seed_tax_and_history,
)
from counties.common.tax_models import TaxUnitRate

LAND_ONLY = tuple(f"0000000400{number:02d}" for number in range(1, 5))
WITHOUT_COORDINATES, WITHOUT_VALUE = "000000050001", "000000050002"
#: It has a value and a living area, but is compared by its land: nothing else is known of it.
ONLY_LAND_KNOWN = "000000050003"


class SurveyAndProjectTests(TestCase):
    def setUp(self):
        self.readiness = BrazoriaActiveSnapshotReadiness()
        seed_report_ready()
        seed_tax_and_history()
        for prop_id in LAND_ONLY:
            seed_home(prop_id, living_area=None)
        seed_home(
            WITHOUT_COORDINATES,
            latitude=None,
            longitude=None,
            coordinate_source="",
            coordinate_source_year=None,
        )
        seed_home(WITHOUT_VALUE, assessed_value=None)
        seed_home(ONLY_LAND_KNOWN, class_code="", year_built=None)
        for model in (PropertyImprovement, PropertyExtraFeature):
            model.objects.filter(prop_id=ONLY_LAND_KNOWN).delete()

    def assert_one_answer(self) -> dict[str, tuple[bool, bool, bool, bool, str | None]]:
        """Both ways agree on every home. Gives what they say of each, and its comparison mode."""
        survey = self.readiness.survey()
        self.assertEqual({key: self.readiness.project(key) for key in survey}, survey)
        return {
            key: (
                home.search_ready,
                home.comparable_ready,
                home.report_ready,
                home.tax_impact_ready,
                home.comparison_mode,
            )
            for key, home in survey.items()
        }

    def test_each_kind_of_home_has_one_answer(self):
        self.assertEqual(
            self.assert_one_answer(),
            {
                SUBJECT: (True, True, True, True, "residential"),
                # They have no tax rows, so no rate either.
                **dict.fromkeys(GOOD_HOMES, (True, True, True, False, "residential")),
                **dict.fromkeys(LAND_ONLY, (True, True, False, False, "land")),
                WITHOUT_COORDINATES: (True, False, False, False, None),
                WITHOUT_VALUE: (True, True, False, False, "residential"),
                # The four homes that a report can use are all of the other mode.
                ONLY_LAND_KNOWN: (True, True, False, False, "land"),
            },
        )

    def test_a_missing_rate_has_one_answer(self):
        TaxUnitRate.objects.filter(county="brazoria").delete()

        self.assertEqual(
            self.assert_one_answer()[SUBJECT], (True, True, True, False, "residential")
        )
        self.assertEqual(
            self.readiness.project(SUBJECT).reason_for("tax"),
            "Adopted 2025 rate unavailable for taxing unit GBC (Brazoria County)",
        )

    def test_too_few_homes_for_a_report_have_one_answer(self):
        PropertyAccount.objects.filter(prop_id=GOOD_HOMES[0]).delete()

        answers = self.assert_one_answer()
        self.assertFalse(any(report for _, _, report, _, _ in answers.values()))
