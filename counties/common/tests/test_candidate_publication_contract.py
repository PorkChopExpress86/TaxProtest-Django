"""Publication behaves identically through the shared Candidate lifecycle for every county."""

import json
import threading
from contextlib import contextmanager
from dataclasses import replace

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.urls import reverse

from counties.common.candidate_lifecycle import publish
from counties.common.candidate_ports import published_identity
from counties.common.county_registry import isolated_registrations, register, registration_for
from counties.common.import_audit import audited_operation
from counties.common.import_review import ImportReviewRejected
from counties.common.import_writers import WriterConflict, county_writer
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation
from counties.common.tests.candidate_contract import (
    BrazosCandidateContract,
    HarrisCandidateContract,
    interrupted_publication,
)

INTERRUPTED = "Interrupted (KeyboardInterrupt)"
HISTORY_WARNING = "The history does not match."
AUDIT_EVIDENCE = {"before", "after", "review_id", "operation_id", "source_years", "county"}


class PublicationContract:
    """Behaviour every county port must give publication."""

    def publish(self) -> ImportOperation:
        with audited_operation(self.county, "apply", actor="operator") as operation:
            publish(operation, self.candidate.pk, user=self.reviewer, reason="Apply reviewed")
        operation.refresh_from_db()
        self.candidate.refresh_from_db()
        return operation

    @contextmanager
    def history_check(self, check):
        """Register the county with ``check`` as its history check, for the block."""
        with isolated_registrations():
            register(replace(registration_for(self.county), history_check=check))
            yield

    def test_a_candidate_that_loses_a_home_requires_review_authorization(self):
        with self.assertRaisesMessage(ImportReviewRejected, "Coverage review approval"):
            self.publish()
        self.assertEqual(self.published_keys(), ["PUBLISHED"])
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "awaiting_review")

    def test_reviewed_candidate_publishes_once_and_repeat_is_already_applied(self):
        self.approve()
        applied = self.publish()
        self.assertEqual(self.candidate.state, "published")
        self.assertEqual(applied.status, "published")
        self.assertEqual(
            applied.publication_after,
            published_identity(self.county) | {"candidate_id": str(self.candidate.pk)},
        )
        self.assertEqual(applied.evidence["application_reason"], "Apply reviewed")
        audit = ImportAuditEntry.objects.get(kind="publication")
        self.assertEqual(set(audit.evidence), AUDIT_EVIDENCE)
        self.assertEqual(audit.evidence["county"], self.candidate.evidence["audit"])
        self.assertEqual(audit.evidence["operation_id"], str(applied.pk))
        self.assertEqual(audit.reason, "Apply reviewed")

        repeated = self.publish()
        self.assertEqual(repeated.status, "already_applied")
        self.assertEqual(repeated.evidence["already_applied"], str(self.candidate.pk))
        self.assertEqual(ImportAuditEntry.objects.filter(kind="publication").count(), 1)

    def test_admin_apply_shows_the_applied_result(self):
        self.approve()
        self.client.force_login(self.reviewer)
        url = reverse("admin:data_importcandidate_apply", args=[self.candidate.pk])
        applied = self.client.post(url, {"reason": "Apply reviewed"}, follow=True)
        self.assertContains(applied, "published")
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "published")
        repeated = self.client.post(url, {"reason": "Apply again"}, follow=True)
        self.assertContains(repeated, "already_applied")
        self.assertEqual(
            list(ImportOperation.objects.filter(intent="apply").values_list("status", flat=True)),
            ["already_applied", "published"],
        )
        self.assertEqual(ImportAuditEntry.objects.filter(kind="publication").count(), 1)

    def test_failed_publication_audit_rolls_back_the_publication(self):
        self.approve()
        before = published_identity(self.county)

        def fail(execute, sql, params, many, context):
            if sql.startswith('INSERT INTO "data_importauditentry"'):
                raise OSError("Final publication audit failed")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail), self.assertRaises(OSError):
            self.publish()
        self.assertEqual(published_identity(self.county), before)
        self.assertEqual(self.published_keys(), ["PUBLISHED"])
        failed = ImportOperation.objects.get(intent="apply")
        self.assertEqual(failed.status, "failed")
        self.assertNotIn("qualified_publication", failed.evidence)
        self.assertIsNone(failed.publication_after)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "approved")

    def test_an_interrupted_application_fails_and_the_candidate_can_be_applied_again(self):
        self.approve()
        before = published_identity(self.county)

        with interrupted_publication(committed=False), self.assertRaises(KeyboardInterrupt):
            self.publish()

        interrupted = ImportOperation.objects.get(intent="apply")
        self.assertEqual(
            (interrupted.status, interrupted.errors, interrupted.warnings),
            ("failed", [INTERRUPTED], []),
        )
        self.assertIsNone(interrupted.publication_before)
        self.assertIsNone(interrupted.publication_after)
        self.assertNotIn("qualified_publication", interrupted.evidence)
        self.assertEqual(published_identity(self.county), before)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "approved")

        self.assertEqual(self.publish().status, "published")

    def test_an_application_interrupted_after_its_commit_stays_published(self):
        self.approve()

        def interrupt(candidate):
            raise KeyboardInterrupt

        with self.history_check(interrupt), self.assertRaises(KeyboardInterrupt):
            self.publish()

        applied = ImportOperation.objects.get(intent="apply")
        self.assertEqual(
            (applied.status, applied.errors, applied.warnings), ("published", [], [INTERRUPTED])
        )
        self.assertEqual(
            applied.publication_after,
            published_identity(self.county) | {"candidate_id": str(self.candidate.pk)},
        )
        self.assertEqual(applied.evidence["qualified_publication"], "Observed atomic publication")
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.state, "published")

    def test_publication_holds_the_writer_and_keeps_previous_rows_readable(self):
        self.approve()
        observed = []

        def observe():
            close_old_connections()
            try:
                observed.append(self.published_keys())
                competing = ImportOperation.objects.create(county=self.county, intent="annual")
                with county_writer(competing):
                    observed.append("acquired")
            except WriterConflict:
                observed.append("rejected")
            finally:
                connection.close()

        # Shared reads wait only for the exchange itself, which starts with its table lock.
        def during_cutover(execute, sql, params, many, context):
            if sql.startswith(("DELETE FROM public.", "LOCK TABLE")) and not observed:
                thread = threading.Thread(target=observe)
                thread.start()
                thread.join(20)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(during_cutover):
            self.publish()
        self.assertEqual(observed, [["PUBLISHED"], "rejected"])
        self.assertEqual(self.candidate.state, "published")

    def test_a_history_check_reads_the_committed_publication_and_its_text_is_a_warning(self):
        self.approve()
        committed = []

        def observe(pk):
            try:
                committed.append(ImportCandidate.objects.get(pk=pk).state)
            finally:
                connection.close()

        def check(candidate):
            thread = threading.Thread(target=observe, args=(candidate.pk,))
            thread.start()
            thread.join(20)
            return HISTORY_WARNING

        with self.history_check(check):
            applied = self.publish()
            repeated = self.publish()

        self.assertEqual(committed, ["published"])
        self.assertEqual(applied.status, "published")
        self.assertEqual(applied.warnings, [HISTORY_WARNING])
        self.assertEqual((repeated.status, repeated.warnings), ("already_applied", []))

    def test_a_history_warning_is_in_no_evidence_a_review_is_bound_to(self):
        self.approve()
        preparing = self.candidate.operation
        preparing.refresh_from_db()
        before = (self.candidate.evidence, preparing.evidence)

        with self.history_check(lambda candidate: HISTORY_WARNING):
            applied = self.publish()

        self.assertEqual(applied.warnings, [HISTORY_WARNING])
        preparing.refresh_from_db()
        self.assertEqual((self.candidate.evidence, preparing.evidence), before)
        self.assertNotIn(HISTORY_WARNING, json.dumps(applied.evidence))
        self.assertEqual(
            applied.publication_after,
            published_identity(self.county) | {"candidate_id": str(self.candidate.pk)},
        )
        self.assertNotIn(HISTORY_WARNING, json.dumps(published_identity(self.county)))

    def test_a_county_without_a_history_check_publishes_with_no_warning(self):
        """The control is the test above: the same publication, with a check, has one."""
        self.approve()
        with self.history_check(None):
            applied = self.publish()

        self.assertEqual((applied.status, applied.warnings), ("published", []))

    def test_a_history_check_with_nothing_to_say_leaves_no_warning(self):
        self.approve()
        checked = []
        with self.history_check(lambda candidate: checked.append(candidate.pk)):
            applied = self.publish()

        self.assertEqual(checked, [self.candidate.pk])
        self.assertEqual((applied.status, applied.warnings), ("published", []))

    def test_a_history_check_that_fails_leaves_the_publication_and_stores_the_failure(self):
        self.approve()

        def fail(candidate):
            raise RuntimeError("Check broke")

        with self.history_check(fail):
            applied = self.publish()

        self.assert_published_with(applied, "Check broke")

    def test_a_history_check_whose_sql_fails_leaves_the_publication_and_stores_the_failure(self):
        self.approve()

        def fail(candidate):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        with self.history_check(fail):
            applied = self.publish()

        self.assert_published_with(applied, "division by zero")

    def assert_published_with(self, applied, failure):
        self.assertEqual(applied.status, "published")
        self.assertNotIn("post_publication_failure", applied.evidence)
        self.assertEqual(self.candidate.state, "published")
        self.assertNotEqual(self.published_keys(), ["PUBLISHED"])
        (warning,) = applied.warnings
        self.assertIn(f"The assessment history check failed: {failure}", warning)


class HarrisPublicationContractTests(
    PublicationContract, HarrisCandidateContract, TransactionTestCase
):
    pass


class BrazosPublicationContractTests(
    PublicationContract, BrazosCandidateContract, TransactionTestCase
):
    pass
