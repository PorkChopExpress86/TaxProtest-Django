"""Candidate admin pages summarise evidence that names every property in a county (issue #321)."""

import copy
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.common.evidence_summary import ENTRY_LIMIT, SAMPLE_SIZE
from counties.common.import_coverage import OutcomePopulation, compare_coverage
from counties.common.import_review import captured_binding
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation

PAGES = ("change", "review", "apply")


def accounts(prefix: str, count: int) -> set[str]:
    return {f"{prefix}{number:012}" for number in range(count)}


class CandidateEvidencePageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("operator", password="test")
        self.client.force_login(self.user)
        kept, lost, added = accounts("K", 3000), accounts("L", 1500), accounts("A", 2500)
        excluded = {
            account: ["No location"] if number % 3 else ["No rate", "No area"]
            for number, account in enumerate(sorted(accounts("X", 3000)))
        }
        rare = {f"R{number}": [f"Rare reason {number:02}"] for number in range(SAMPLE_SIZE)}
        self.coverage = compare_coverage(
            {"search": OutcomePopulation(kept | lost), "tax": OutcomePopulation(set())},
            {
                "search": OutcomePopulation(kept | added, exclusions=excluded | rare),
                "tax": OutcomePopulation(set(), supported=False, reason="No rates imported"),
            },
        )
        self.evidence = {
            "coverage": self.coverage,
            "completeness": [{"metric": "Bedrooms", "missing": 327}],
            "long_list": [f"entry {number}" for number in range(ENTRY_LIMIT + 1234)],
            "long_mapping": {f"key {number}": number for number in range(ENTRY_LIMIT + 5)},
        }
        operation = ImportOperation.objects.create(
            county="harris", intent="import", evidence={"validation": {"valid": True}}
        )
        self.candidate = ImportCandidate.objects.create(
            county="harris",
            operation=operation,
            storage_schema="harris_candidate_test",
            state="awaiting_review",
            evidence=copy.deepcopy(self.evidence),
        )

    def url(self, page: str) -> str:
        return reverse(f"admin:data_importcandidate_{page}", args=[self.candidate.pk])

    def test_every_page_is_small_and_explains_the_decision(self):
        self.assertGreater(len(json.dumps(self.evidence)), 150_000)
        for page in PAGES:
            with self.subTest(page):
                response = self.client.get(self.url(page))
                self.assertLess(len(response.content), 40_000)
                self.assertContains(response, "search: unexplained loss exceeds 1%")
                self.assertContains(
                    response,
                    "<tr><th>search</th><td>4,500</td><td>5,500</td><td>2,500</td>"
                    "<td>1,500</td><td>3,010</td></tr>",
                    html=True,
                )
                self.assertContains(response, "tax (not supported: No rates imported)")
                self.assertContains(response, self.url("evidence"))

    def test_samples_and_counts_say_what_is_left_out(self):
        page = self.client.get(self.url("review"))
        self.assertContains(page, "Lost, first 10 of 1,500: L000000000000, ")
        self.assertContains(page, "Added, first 10 of 2,500: A000000000000, ")
        self.assertNotContains(page, "L000000000010")
        self.assertContains(page, "Excluded, 2,000: No location")
        self.assertContains(page, "Excluded, 1,000: No rate; No area")
        self.assertContains(page, "2 more exclusion reasons")
        self.assertContains(page, "&quot;Bedrooms&quot;")
        self.assertContains(page, "… 1,234 more")
        self.assertContains(page, "&quot;…&quot;: &quot;5 more&quot;")
        self.assertNotContains(page, f"entry {ENTRY_LIMIT}&quot;")
        self.assertNotContains(page, f"key {ENTRY_LIMIT}&quot;")

    def test_a_hard_failure_is_shown(self):
        self.candidate.evidence["coverage"] = compare_coverage(
            {"search": OutcomePopulation({"1"})}, {"search": OutcomePopulation(set())}
        )
        self.candidate.save()
        for page in PAGES:
            with self.subTest(page):
                self.assertContains(
                    self.client.get(self.url(page)),
                    "Cannot be published: search: zero eligible records for a supported outcome",
                )

    def test_a_candidate_without_coverage_still_has_its_pages(self):
        self.candidate.evidence = {}
        self.candidate.save()
        for page in PAGES:
            with self.subTest(page):
                self.assertContains(
                    self.client.get(self.url(page)), "No coverage comparison recorded"
                )

    def test_the_download_is_the_whole_stored_evidence(self):
        response = self.client.get(self.url("evidence"))
        self.assertEqual(json.loads(response.content), self.evidence)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn(f"candidate-{self.candidate.pk}.json", response["Content-Disposition"])

    def test_the_download_needs_permission_to_view_candidates(self):
        clerk = get_user_model().objects.create_user("clerk", password="test", is_staff=True)
        self.client.force_login(clerk)
        self.assertEqual(self.client.get(self.url("evidence")).status_code, 403)
        clerk.user_permissions.add(Permission.objects.get(codename="view_importcandidate"))
        self.assertEqual(self.client.get(self.url("evidence")).status_code, 200)

    def test_the_list_and_the_candidate_link_to_the_page_that_does_the_next_step(self):
        for state in CandidateState:
            with self.subTest(state):
                ImportCandidate.objects.update(state=state)
                page, label = {
                    "awaiting_review": ("review", "Review and approve"),
                    "approved": ("apply", "Apply (publish)"),
                    "prepared": ("apply", "Apply (publish)"),
                }.get(state, (None, None))
                link = page and f'<a href="{self.url(page)}">{label}</a>'
                listed = self.client.get(reverse("admin:data_importcandidate_changelist"))
                shown = self.client.get(self.url("change"))
                self.assertContains(listed, "Next step")
                if link:
                    self.assertContains(listed, link, html=True)
                    self.assertContains(shown, f"Next step: {link}")
                else:
                    self.assertNotContains(listed, "Review and approve")
                    self.assertNotContains(listed, "Apply (publish)")
                    self.assertNotContains(shown, "Next step")

    def test_a_candidate_left_behind_by_a_publication_has_no_next_step_to_follow(self):
        ImportCandidate.objects.create(
            county="harris",
            operation=ImportOperation.objects.create(county="harris", intent="import"),
            storage_schema="harris_candidate_newer",
            state="published",
        )
        for state in ("awaiting_review", "approved", "prepared"):
            ImportCandidate.objects.filter(pk=self.candidate.pk).update(state=state)
            for page in (
                reverse("admin:data_importcandidate_changelist"),
                self.url("change"),
            ):
                with self.subTest(state=state, page=page):
                    response = self.client.get(page)
                    self.assertContains(response, "Out of date: cannot be published")
                    self.assertNotContains(response, "Review and approve")
                    self.assertNotContains(response, "Apply (publish)")

    def test_more_waiting_candidates_add_no_queries_to_the_list(self):
        def list_queries():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(reverse("admin:data_importcandidate_changelist"))
            return len(queries)

        list_queries()  # The first request also fills the caches of the process.
        one = list_queries()
        for number in range(9):
            ImportCandidate.objects.create(
                county="harris",
                operation=ImportOperation.objects.create(county="harris", intent="import"),
                storage_schema=f"harris_candidate_waiting_{number}",
                state="awaiting_review",
            )
        self.assertEqual(list_queries(), one)

    def test_only_a_reviewer_is_shown_the_next_step(self):
        clerk = get_user_model().objects.create_user("clerk", password="test", is_staff=True)
        clerk.user_permissions.add(Permission.objects.get(codename="view_importcandidate"))
        self.client.force_login(clerk)
        for page in (
            reverse("admin:data_importcandidate_changelist"),
            self.url("change"),
        ):
            self.assertNotContains(self.client.get(page), "Next step")

    def test_the_review_page_links_to_its_decision_form(self):
        page = self.client.get(self.url("review"))
        self.assertContains(page, '<a href="#review-decision">')
        self.assertContains(page, 'id="review-decision"')

    def test_viewing_changes_neither_the_evidence_nor_its_binding(self):
        binding = captured_binding(self.candidate)
        for page in PAGES:
            self.client.get(self.url(page))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.evidence, self.evidence)
        self.assertContains(self.client.get(self.url("review")), binding)

    def test_the_candidate_list_does_not_read_the_evidence(self):
        with CaptureQueriesContext(
            connection,
        ) as queries:
            response = self.client.get(reverse("admin:data_importcandidate_changelist"))
        self.assertContains(response, str(self.candidate.pk))
        self.assertFalse(
            [
                query["sql"]
                for query in queries
                if '"data_importcandidate"."evidence"' in query["sql"]
            ]
        )
