"""The Import disposition read over a finished Import operation row (ADR-0023).

Rows here are built directly to pin what the classification never does: raise after a
successful publication, classify an unfinished operation, or change the row. Real runs
of each county are classified in that county's own tests.
"""

from uuid import UUID

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from counties.common.import_disposition import (
    ImportDispositionKind,
    disposition_for,
    import_disposition,
)
from counties.common.models import ImportCandidate, ImportOperation

CANDIDATE = UUID("11111111-2222-3333-4444-555555555555")


class PublishedDispositionTests(TestCase):
    def test_a_publication_with_a_later_failure_is_still_published(self):
        operation = ImportOperation.objects.create(
            county="harris",
            intent="full",
            status="published",
            evidence={
                "candidate_id": str(CANDIDATE),
                "post_publication_failure": "Readiness refresh failed",
            },
            warnings=["Readiness refresh failed"],
        )

        disposition = import_disposition(operation, subject="Harris import")

        self.assertIs(disposition.kind, ImportDispositionKind.PUBLISHED)
        self.assertEqual(disposition.operation_id, operation.pk)
        self.assertEqual(disposition.candidate_id, CANDIDATE)
        self.assertFalse(disposition.incomplete)
        self.assertIsNone(disposition.notice)

    def test_a_publication_never_raises_over_unexpected_evidence(self):
        for evidence in ({}, {"candidate_id": "not-a-uuid"}, {"candidate_id": None}):
            with self.subTest(evidence=evidence):
                operation = ImportOperation.objects.create(
                    county="brazos", intent="annual", status="published", evidence=evidence
                )

                disposition = import_disposition(operation, subject="Brazos annual import")

                self.assertIs(disposition.kind, ImportDispositionKind.PUBLISHED)
                self.assertIsNone(disposition.candidate_id)


class DispositionForTests(TestCase):
    def test_an_operation_id_classifies_the_operation_it_names(self):
        operation = ImportOperation.objects.create(
            county="harris",
            intent="full",
            status="blocked",
            evidence={"candidate_id": str(CANDIDATE)},
        )

        for operation_id in (operation.pk, str(operation.pk)):
            with self.subTest(operation_id=operation_id):
                self.assertEqual(
                    disposition_for(operation_id, subject="Harris import"),
                    import_disposition(operation, subject="Harris import"),
                )


class MissingCandidateIdTests(TestCase):
    """A finished import whose evidence lacks a usable candidate id still classifies."""

    def test_a_held_operation_without_a_candidate_id_is_held_and_names_none(self):
        for status, held in (
            ("prepared", "prepared"),
            ("awaiting_review", "awaiting_review"),
            ("blocked", "blocked"),
            ("partial", "blocked (incomplete)"),
        ):
            for evidence in ({}, {"candidate_id": "not-a-uuid"}):
                with self.subTest(status=status, evidence=evidence):
                    operation = ImportOperation.objects.create(
                        county="harris", intent="full", status=status, evidence=evidence
                    )

                    disposition = import_disposition(operation, subject="Harris import")

                    self.assertIs(disposition.kind, ImportDispositionKind.HELD)
                    self.assertIsNone(disposition.candidate_id)
                    self.assertEqual(
                        disposition.notice,
                        f"Harris import {held}; published data unchanged. "
                        f"Operation {operation.pk}. "
                        "Review in Django admin /admin/data/importcandidate/.",
                    )

    def test_an_already_applied_operation_without_a_candidate_id_names_none(self):
        operation = ImportOperation.objects.create(
            county="harris", intent="full", status="already_applied", evidence={}
        )

        disposition = import_disposition(operation, subject="Harris import")

        self.assertIs(disposition.kind, ImportDispositionKind.ALREADY_APPLIED)
        self.assertIsNone(disposition.candidate_id)
        self.assertEqual(
            disposition.notice,
            f"Harris import already applied earlier; no new write. Operation {operation.pk}.",
        )


class UnsettledOperationTests(TestCase):
    def test_an_unfinished_or_non_import_operation_has_no_disposition(self):
        for intent, status in (
            ("full", "running"),
            ("cad_source_staging", "completed"),
            ("annual", "validated"),
        ):
            with self.subTest(intent=intent, status=status):
                operation = ImportOperation.objects.create(
                    county="brazos", intent=intent, status=status
                )

                with self.assertRaises(ValueError):
                    import_disposition(operation, subject="Brazos import")


class PreviewDispositionTests(TestCase):
    def test_a_best_effort_preview_after_a_failed_fetch_is_previewed_and_incomplete(self):
        # A best-effort preview whose download stage failed still validates the sources
        # it has, so it ends partial without ever preparing a candidate.
        operation = ImportOperation.objects.create(
            county="harris", intent="preview", status="partial", evidence={"sources": []}
        )

        disposition = import_disposition(operation, subject="Harris import")

        self.assertIs(disposition.kind, ImportDispositionKind.PREVIEWED)
        self.assertIsNone(disposition.candidate_id)
        self.assertTrue(disposition.incomplete)
        self.assertIsNone(disposition.notice)

    def test_a_failed_preview_is_failed(self):
        operation = ImportOperation.objects.create(
            county="harris", intent="preview", status="failed"
        )

        disposition = import_disposition(operation, subject="Harris import")

        self.assertIs(disposition.kind, ImportDispositionKind.FAILED)
        self.assertIsNone(disposition.candidate_id)


class ReadyHomesTests(TestCase):
    """The line that says how many homes of the candidate are ready for each outcome (#691)."""

    COUNTS = {"search": 12345, "comparable": 0, "report": 7, "tax": 3}

    def coverage(self, *unsupported):
        return {
            "outcomes": {
                name: {"supported": name not in unsupported, "total_ready": count}
                for name, count in self.COUNTS.items()
            }
        }

    def operation(self, status, evidence, *, intent="full"):
        operation = ImportOperation.objects.create(county="harris", intent=intent, status=status)
        candidate = ImportCandidate.objects.create(
            operation=operation,
            county="harris",
            storage_schema=str(operation.pk),
            evidence=evidence,
        )
        key = "already_applied" if status == "already_applied" else "candidate_id"
        operation.evidence = {key: str(candidate.pk)}
        operation.save()
        return operation

    def ready_homes(self, *args, **kwargs):
        operation = self.operation(*args, **kwargs)
        return import_disposition(operation, subject="Harris import").ready_homes

    def test_a_published_or_held_candidate_has_its_ready_homes_counted(self):
        for status in ("published", "prepared", "awaiting_review", "blocked", "partial"):
            with self.subTest(status=status):
                self.assertEqual(
                    self.ready_homes(status, {"coverage": self.coverage()}),
                    "Homes ready in this import: 12,345 for search, 0 for comparables, "
                    "7 for reports.",
                )

    def test_an_unsupported_outcome_is_named_and_not_counted(self):
        self.assertEqual(
            self.ready_homes("published", {"coverage": self.coverage("comparable", "report")}),
            "Homes ready in this import: 12,345 for search, comparables not supported, "
            "reports not supported.",
        )

    def test_an_import_that_neither_published_nor_held_has_no_line(self):
        for status, intent in (
            ("failed", "full"),
            ("already_applied", "full"),
            ("completed", "preview"),
            ("partial", "preview"),
        ):
            with self.subTest(status=status, intent=intent):
                self.assertIsNone(
                    self.ready_homes(status, {"coverage": self.coverage()}, intent=intent)
                )

    def test_a_candidate_without_stored_coverage_has_no_line(self):
        one_missing = self.coverage()
        del one_missing["outcomes"]["report"]
        for evidence in (
            {},
            {"coverage": None},
            {"coverage": {}},
            {"coverage": {"outcomes": {}}},
            {"coverage": one_missing},
        ):
            for status in ("published", "awaiting_review"):
                with self.subTest(status=status, evidence=evidence):
                    self.assertIsNone(self.ready_homes(status, evidence))

    def test_an_operation_that_names_no_stored_candidate_has_no_line(self):
        for status in ("published", "awaiting_review"):
            for evidence in ({}, {"candidate_id": str(CANDIDATE)}):
                with self.subTest(status=status, evidence=evidence):
                    operation = ImportOperation.objects.create(
                        county="harris", intent="full", status=status, evidence=evidence
                    )

                    disposition = import_disposition(operation, subject="Harris import")

                    self.assertIsNone(disposition.ready_homes)

    def test_the_counts_are_read_without_the_rest_of_the_evidence(self):
        # A whole county's evidence runs to tens of megabytes (#321).
        operation = self.operation("published", {"coverage": self.coverage()})

        with CaptureQueriesContext(connection) as queries:
            import_disposition(operation, subject="Harris import")

        self.assertEqual(len(queries), 1)
        selected = queries[0]["sql"].partition(" FROM ")[0]
        self.assertNotRegex(selected, r'"evidence"(,|$| AS )')
