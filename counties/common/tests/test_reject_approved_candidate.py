"""An operator can withdraw an approval by rejecting the candidate, until it is applied."""

from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from counties.common.import_states import CandidateState
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation
from counties.common.tests.candidate_contract import (
    BrazoriaCandidateContract,
    BrazosCandidateContract,
    HarrisCandidateContract,
)
from counties.common.tests.test_check_running_imports import listing
from counties.common.tests.test_scheduled_source_cleanup import (
    AdminDecisions,
    clean_up,
    days_ago,
)

DECIDED = "Candidate already has a review decision or publication"


class RejectApprovedContract(AdminDecisions):
    """The same in every county, through the pages that an operator uses."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.reviewer)
        self.assertEqual(self.review(self.candidate, "approved"), "approved")

    def has_schema(self) -> bool:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s",
                [self.candidate.storage_schema],
            )
            return cursor.fetchone()[0] == 1

    def reviews(self) -> list[ImportAuditEntry]:
        return list(
            self.candidate.operation.audit_entries.filter(kind="coverage_review").order_by("pk")
        )

    def assert_withdrawn(self) -> None:
        """The candidate is rejected and dated, its schema is gone, and both decisions are kept."""
        self.assertEqual(self.candidate.state, "rejected")
        self.assertIsNotNone(self.candidate.rejected_at)
        self.assertFalse(self.has_schema())
        approval, rejection = self.reviews()
        self.assertEqual((approval.result, rejection.result), ("approved", "rejected"))
        self.assertEqual(rejection.reason, "Decided")
        self.assertNotIn("rejection", rejection.evidence)

    def assert_refused(self, decision: str, message: str) -> None:
        """The decision changes nothing, and its audit entry says why."""
        state, schema = self.candidate.state, self.has_schema()

        self.assertEqual(self.review(self.candidate, decision), state)

        self.assertEqual(self.has_schema(), schema)
        self.assertIn(message, self.reviews()[-1].evidence["rejection"])

    def test_one_that_is_out_of_date_can_be_rejected(self):
        self.add_published_record("CHANGED")
        self.assertEqual(self.apply(self.candidate), "approved")
        self.assertIn(str(self.candidate.pk), listing())

        self.review(self.candidate, "rejected")

        self.assert_withdrawn()
        self.assertNotIn(str(self.candidate.pk), listing())

    def test_one_that_could_be_applied_can_be_rejected_and_then_not_applied(self):
        published = self.published_keys()

        self.review(self.candidate, "rejected")

        self.assert_withdrawn()
        self.assertEqual(self.apply(self.candidate), "rejected")
        self.assertEqual(self.published_keys(), published)

    def test_a_second_approval_is_refused(self):
        self.assert_refused("approved", DECIDED)

        self.assertEqual(self.candidate.state, "approved")
        self.assertTrue(self.has_schema())

    def test_no_decision_follows_a_rejection_or_a_publication(self):
        for state in ("rejected", "published", "superseded"):
            ImportCandidate.objects.filter(pk=self.candidate.pk).update(state=state)
            self.candidate.refresh_from_db()
            for decision in ("approved", "rejected"):
                with self.subTest(state=state, decision=decision):
                    self.assert_refused(decision, DECIDED)

    def test_a_page_from_before_the_approval_cannot_reject(self):
        approval = self.reviews()[0]
        url = reverse("admin:data_importcandidate_review", args=[self.candidate.pk])

        self.client.post(
            url,
            {"decision": "rejected", "reason": "Old page", "binding": approval.evidence["binding"]},
        )

        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "approved")
        self.assertTrue(self.has_schema())
        self.assertIn(
            "Review evidence changed; reload and review fresh evidence",
            self.reviews()[-1].evidence["rejection"],
        )

    def test_a_rejection_needs_a_reason_and_the_permission(self):
        url = reverse("admin:data_importcandidate_review", args=[self.candidate.pk])
        binding = self.client.get(url).context["form"]["binding"].value()
        form = {"decision": "rejected", "reason": "", "binding": binding}
        self.assertContains(self.client.post(url, form), "This field is required")

        clerk = get_user_model().objects.create_user("clerk", password="test", is_staff=True)
        clerk.user_permissions.add(
            Permission.objects.get(codename="view_importcandidate", content_type__app_label="data")
        )
        self.client.force_login(clerk)
        self.assertEqual(self.client.post(url, {**form, "reason": "No"}).status_code, 403)

        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "approved")
        self.assertEqual(len(self.reviews()), 1)

    def test_its_files_go_90_days_after_the_rejection(self):
        files = [Path(source["path"]) for source in self.candidate.sources]
        ImportCandidate.objects.filter(pk=self.candidate.pk).update(created_at=days_ago(200))
        clean_up(self.county)
        self.assertTrue(files and all(path.is_file() for path in files))
        self.review(self.candidate, "rejected")

        for days, kept in ((89, True), (90, False)):
            ImportCandidate.objects.filter(pk=self.candidate.pk).update(rejected_at=days_ago(days))
            clean_up(self.county)
            self.assertEqual({path.is_file() for path in files}, {kept}, days)


class HarrisRejectApprovedTests(
    RejectApprovedContract, HarrisCandidateContract, TransactionTestCase
):
    pass


class BrazosRejectApprovedTests(
    RejectApprovedContract, BrazosCandidateContract, TransactionTestCase
):
    pass


class BrazoriaRejectApprovedTests(
    RejectApprovedContract, BrazoriaCandidateContract, TransactionTestCase
):
    pass


class ReviewPageTests(TestCase):
    """The page offers what a decision can still do in each state."""

    STILL_REJECT = "This candidate is approved. You can still reject it"
    MAY_REJECT = "You may reject this candidate with a justification"

    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_superuser("operator", password="test")
        )
        operation = ImportOperation.objects.create(
            county="harris", intent="import", evidence={"validation": {"valid": True}}
        )
        self.candidate = ImportCandidate.objects.create(
            county="harris",
            operation=operation,
            storage_schema="harris_candidate_test",
            sources=[{"path": "/sources/a.txt", "sha256": "0"}],
            evidence={
                "coverage": {
                    "hard_failures": [],
                    "review_reasons": [],
                    "requires_review": True,
                    "outcomes": {},
                }
            },
        )

    def page(self, name: str = "review"):
        return self.client.get(
            reverse(f"admin:data_importcandidate_{name}", args=[self.candidate.pk])
        )

    def test_the_sentences_and_the_choice_of_each_state(self):
        for state in CandidateState:
            with self.subTest(state):
                ImportCandidate.objects.update(state=state)
                page = self.page()
                approved = state == "approved"
                # Without a selected option, the browser shows the first one, the approval.
                self.assertContains(page, '<option value="rejected" selected>', count=int(approved))
                self.assertContains(page, " selected>", count=int(approved))
                self.assertContains(page, "<option ", count=2)
                self.assertContains(page, self.STILL_REJECT, count=int(approved))
                self.assertContains(page, "Approving it again is refused", count=int(approved))
                # Of the states with an "Approval unavailable" line, only this one can be rejected.
                self.assertContains(page, self.MAY_REJECT, count=int(state == "blocked"))
                self.assertContains(
                    page,
                    "Approval unavailable",
                    count=int(state in ("blocked", "rejected", "published", "superseded")),
                )

    def test_one_without_evidence_offers_a_rejection_only_once_it_is_blocked(self):
        """Its worker may still run, or the next operation blocks it and the binding is then old."""
        ImportCandidate.objects.update(evidence={})
        for state, offered in (("preparing", 0), ("blocked", 1)):
            with self.subTest(state):
                ImportCandidate.objects.update(state=state)
                page = self.page()
                self.assertContains(page, "Approval unavailable: Candidate coverage", count=1)
                self.assertContains(page, self.MAY_REJECT, count=offered)

    def test_a_form_without_a_reason_comes_back_with_the_same_sentences(self):
        url = reverse("admin:data_importcandidate_review", args=[self.candidate.pk])
        for state, sentence in (("blocked", self.MAY_REJECT), ("approved", self.STILL_REJECT)):
            with self.subTest(state):
                ImportCandidate.objects.update(state=state)
                form = {"decision": "rejected", "reason": " ", "binding": "any"}
                page = self.client.post(url, form)
                self.assertContains(page, "This field is required")
                self.assertContains(page, sentence)

    def test_the_history_tells_a_refused_attempt_from_a_rejection(self):
        for reason, evidence in (
            ("Tried too late", {"rejection": "Published baseline changed"}),
            ("Not wanted", {}),
        ):
            ImportAuditEntry.objects.create(
                operation=self.candidate.operation,
                kind="coverage_review",
                actor="operator",
                reason=reason,
                evidence=evidence,
                result="rejected",
            )

        page = self.page("change")

        self.assertContains(page, "refused: Published baseline changed — Tried too late")
        self.assertContains(page, "rejected — Not wanted")
        self.assertNotContains(page, "rejected — Tried too late")
