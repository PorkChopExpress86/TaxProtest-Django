"""When the comparison with the published homes asks for a review (ADR-0010)."""

from django.test import SimpleTestCase

from counties.common.import_coverage import OutcomePopulation, compare_coverage

NONE = OutcomePopulation(set())
HOME = OutcomePopulation({"1"})


class FirstImportTests(SimpleTestCase):
    def test_an_import_with_no_published_home_to_lose_needs_no_review(self):
        coverage = compare_coverage(
            {"search": NONE, "comparable": NONE}, {"search": HOME, "comparable": HOME}
        )

        self.assertEqual(coverage["review_reasons"], [])
        self.assertIs(coverage["requires_review"], False)
        self.assertIs(coverage["automatic_publication_allowed"], True)

    def test_a_new_outcome_beside_published_homes_still_needs_a_review(self):
        coverage = compare_coverage(
            {"search": HOME, "comparable": NONE}, {"search": HOME, "comparable": HOME}
        )

        self.assertEqual(
            coverage["review_reasons"], ["comparable: eligible comparison baseline unavailable"]
        )
        self.assertIs(coverage["automatic_publication_allowed"], False)

    def test_a_first_import_without_a_ready_home_is_still_refused(self):
        coverage = compare_coverage({"search": NONE}, {"search": NONE})

        self.assertEqual(
            coverage["hard_failures"], ["search: zero eligible records for a supported outcome"]
        )
        self.assertIs(coverage["automatic_publication_allowed"], False)
