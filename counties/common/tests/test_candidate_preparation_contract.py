"""Preparation behaves identically through the shared Candidate lifecycle for every county."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from django.db import DataError, connection
from django.test import TransactionTestCase

from counties.common.candidate_lifecycle import prepare, publish
from counties.common.candidate_ports import published_identity
from counties.common.import_audit import audited_operation
from counties.common.import_writers import recover_writer
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tests.candidate_contract import (
    BrazoriaCandidateContract,
    BrazosCandidateContract,
    HarrisCandidateContract,
    interrupted_publication,
)
from counties.common.tests.test_candidate_schema_retirement import schema_exists

INTERRUPTED = "Interrupted (KeyboardInterrupt)"


class PreparationContract:
    """Behaviour every county port must give preparation, with the load step swapped."""

    def prepare_fixture(self, *, ready=True, **publication):
        with audited_operation(self.county, "fixture", actor="operator") as operation:
            prepared = prepare(operation, self.fixture_load(operation, ready=ready), **publication)
        operation.refresh_from_db()
        prepared.candidate.refresh_from_db()
        return operation, prepared.candidate

    def publish_setup_candidate(self):
        self.approve()
        with audited_operation(self.county, "apply", actor="operator") as operation:
            publish(operation, self.candidate.pk, user=self.reviewer, reason="Apply reviewed")

    def test_a_candidate_whose_ending_cannot_be_saved_is_not_left_preparing(self):
        real_save = ImportCandidate.save

        def save(candidate, *args, **kwargs):
            if kwargs.get("force_insert"):
                return real_save(candidate, *args, **kwargs)
            raise DataError("Candidate evidence is too large")

        with (
            self.assertRaisesMessage(DataError, "too large"),
            audited_operation(self.county, "fixture", actor="operator") as operation,
            patch.object(ImportCandidate, "save", save),
        ):
            prepare(operation, self.fixture_load(operation))
        operation.refresh_from_db()
        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual(operation.status, "failed")
        self.assertIsNotNone(operation.finished_at)
        self.assertEqual(candidate.state, "blocked")
        self.assertIn("too large", candidate.evidence["error"])

    def test_only_a_load_that_keeps_published_rows_is_seeded_with_them(self):
        for replaces_published, staged in ((False, ["PUBLISHED"]), (True, [])):
            with self.subTest(replaces_published=replaces_published):
                seen = []
                with audited_operation(self.county, "fixture", actor="operator") as operation:
                    load = self.fixture_load(operation)

                    def run(candidate, operation, write=load.run, seen=seen):
                        seen.extend(self.published_keys())
                        return write(candidate, operation)

                    prepare(
                        operation,
                        replace(load, run=run, replaces_published=replaces_published),
                    )
                self.assertEqual(seen, staged)
                self.assertEqual(self.published_keys(), ["PUBLISHED"])

    def test_a_candidate_that_loses_a_home_awaits_review(self):
        before = published_identity(self.county)
        operation, candidate = self.prepare_fixture()
        self.assertEqual(candidate.state, "awaiting_review")
        self.assertEqual(operation.status, "awaiting_review")
        self.assertEqual(operation.evidence["candidate_id"], str(candidate.pk))
        self.assertEqual(candidate.baseline, before)
        self.assertEqual(candidate.evidence["fixture"], "rows written")
        self.assertTrue(candidate.evidence["coverage"]["requires_review"])
        self.assertEqual(
            [Path(source["path"]).name for source in candidate.sources], ["fixture-source.txt"]
        )
        self.assertEqual(published_identity(self.county), before)
        self.assertEqual(self.published_keys(), ["PUBLISHED"])

    def test_a_candidate_that_loses_a_home_is_not_published_automatically(self):
        before = published_identity(self.county)
        _, candidate = self.prepare_fixture(automatic_publication=True)
        self.assertEqual(candidate.state, "awaiting_review")
        self.assertEqual(published_identity(self.county), before)

    def test_hard_coverage_failure_is_blocked(self):
        operation, candidate = self.prepare_fixture(ready=False)
        self.assertEqual(candidate.state, "blocked")
        self.assertEqual(operation.status, "blocked")
        self.assertIn(
            "search: zero eligible records for a supported outcome",
            candidate.evidence["coverage"]["hard_failures"],
        )
        self.assertEqual(self.published_keys(), ["PUBLISHED"])

    def test_within_threshold_candidate_is_prepared_and_a_preview_never_applies(self):
        self.write_candidate_rows(ready=True)
        before = published_identity(self.county)
        operation, candidate = self.prepare_fixture()
        self.assertEqual(candidate.state, "prepared")
        self.assertEqual(operation.status, "prepared")
        self.assertTrue(candidate.evidence["coverage"]["automatic_publication_allowed"])
        self.assertEqual(published_identity(self.county), before)

    def test_within_threshold_candidate_publishes_automatically_when_asked(self):
        self.write_candidate_rows(ready=True)
        operation, candidate = self.prepare_fixture(
            automatic_publication=True, reason="Scheduled import"
        )
        self.assertEqual(candidate.state, "published")
        self.assertEqual(operation.status, "published")
        self.assertEqual(
            operation.publication_after,
            published_identity(self.county) | {"candidate_id": str(candidate.pk)},
        )

    def test_load_failure_blocks_with_error_sources_and_evidence_saved(self):
        self.publish_setup_candidate()
        published = published_identity(self.county)
        inherited = {source["path"] for source in self.candidate.sources}
        with (
            self.assertRaisesMessage(OSError, "Source unreadable"),
            audited_operation(self.county, "fixture", actor="operator") as operation,
        ):
            load = replace(
                self.fixture_load(operation, failure=OSError("Source unreadable")),
                carries_published=True,
            )
            prepare(operation, load)
        self.assertEqual(published_identity(self.county), published)
        operation = ImportOperation.objects.get(intent="fixture")
        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.evidence["candidate_id"], str(candidate.pk))
        self.assertEqual(operation.evidence["validation"], {"valid": True})
        self.assertEqual(candidate.state, "blocked")
        self.assertEqual(candidate.evidence["error"], "Source unreadable")
        self.assertEqual(candidate.request, dict(load.identity))
        self.assertEqual(
            {source["path"] for source in candidate.sources},
            inherited | {str(self.root / "fixture-source.txt")},
        )
        self.assertEqual(
            {
                source["path"]
                for source in candidate.sources
                if source.get("reference") == "inherited"
            },
            inherited,
        )

    def interrupted_import(self, interruption=KeyboardInterrupt, **options):
        """Prepare a candidate that is interrupted, and return what is stored of it."""
        failure = options.pop("failure", None)
        with (
            self.assertRaises(interruption) as raised,
            audited_operation(self.county, "fixture", actor="operator") as operation,
        ):
            prepare(operation, self.fixture_load(operation, failure=failure), **options)
        if failure is not None:
            self.assertIs(raised.exception, failure)
        operation = ImportOperation.objects.get(pk=operation.pk)
        self.assertIsNotNone(operation.finished_at)
        return operation, ImportCandidate.objects.get(operation=operation)

    def test_an_interrupted_load_fails_the_import_and_blocks_its_candidate(self):
        published = published_identity(self.county)
        for interruption, error in (
            (KeyboardInterrupt(), INTERRUPTED),
            (SystemExit(1), "Interrupted (SystemExit)"),
        ):
            with self.subTest(error):
                operation, candidate = self.interrupted_import(
                    type(interruption), failure=interruption
                )
                self.assertEqual((operation.status, operation.errors), ("failed", [error]))
                self.assertEqual((candidate.state, candidate.evidence["error"]), ("blocked", error))
                self.assertFalse(schema_exists(candidate))
                self.assertEqual(published_identity(self.county), published)
                self.assertEqual(self.published_keys(), ["PUBLISHED"])

    def test_a_cleanup_that_fails_after_an_interrupted_load_does_not_hide_the_interruption(self):
        def clean_up_badly(candidate, operation):
            try:
                raise KeyboardInterrupt
            finally:
                raise OSError("Temporary files could not be removed")

        with (
            self.assertRaises(KeyboardInterrupt),
            audited_operation(self.county, "fixture", actor="operator") as operation,
        ):
            prepare(operation, replace(self.fixture_load(operation), run=clean_up_badly))

        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual((candidate.state, candidate.evidence["error"]), ("blocked", INTERRUPTED))

    def test_an_automatic_publication_interrupted_before_its_commit_stays_prepared(self):
        self.write_candidate_rows(ready=True)
        published = published_identity(self.county)
        with interrupted_publication(committed=False):
            operation, candidate = self.interrupted_import(automatic_publication=True)

        self.assertEqual(
            (operation.status, operation.errors, operation.warnings),
            ("prepared", [], [INTERRUPTED]),
        )
        self.assertIsNone(operation.publication_after)
        self.assertNotIn("qualified_publication", operation.evidence)
        self.assertEqual(candidate.state, "prepared")
        self.assertTrue(schema_exists(candidate))
        self.assertEqual(published_identity(self.county), published)

    def test_an_automatic_publication_interrupted_after_its_commit_stays_published(self):
        self.write_candidate_rows(ready=True)
        with interrupted_publication(committed=True):
            operation, candidate = self.interrupted_import(automatic_publication=True)

        self.assertEqual(
            (operation.status, operation.errors, operation.warnings),
            ("published", [], [INTERRUPTED]),
        )
        self.assertEqual(
            operation.publication_after,
            published_identity(self.county) | {"candidate_id": str(candidate.pk)},
        )
        self.assertEqual(operation.evidence["qualified_publication"], "Observed atomic publication")
        self.assertEqual(candidate.state, "published")

    def test_an_interruption_leaves_when_the_database_session_is_lost_with_it(self):
        """The entry says so, and the next import blocks the candidate it left preparing."""

        def lose_session(candidate, operation):
            connection.connection.close()
            raise KeyboardInterrupt

        with (
            closing(connection),  # the next command has a session of its own
            self.assertRaises(KeyboardInterrupt),
            audited_operation(self.county, "fixture", actor="operator") as operation,
        ):
            prepare(operation, replace(self.fixture_load(operation), run=lose_session))

        operation = ImportOperation.objects.get(pk=operation.pk)
        self.assertEqual((operation.status, operation.errors), ("failed", [INTERRUPTED]))
        self.assertIsNotNone(operation.finished_at)
        self.assertEqual(operation.candidate.state, "preparing")
        recover_writer(operation, actor="operator", reason="The session was lost")
        with audited_operation(self.county, "fixture", actor="operator"):
            pass
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        candidate = ImportCandidate.objects.get(operation=operation)
        self.assertEqual(candidate.state, "blocked")
        self.assertFalse(schema_exists(candidate))


class FirstImportContract:
    """Where no published home is ready, an import has nothing to lose and needs no review."""

    first_import = True

    def test_it_is_published_at_once(self):
        with audited_operation(self.county, "fixture", actor="operator") as operation:
            candidate = prepare(
                operation, self.fixture_load(operation), automatic_publication=True
            ).candidate
        candidate.refresh_from_db()
        self.assertEqual(candidate.state, "published")
        self.assertFalse(candidate.evidence["coverage"]["requires_review"])
        self.assertIn("C0", self.published_keys())

    def test_with_no_ready_home_it_is_blocked(self):
        with audited_operation(self.county, "fixture", actor="operator") as operation:
            candidate = prepare(
                operation, self.fixture_load(operation, ready=False), automatic_publication=True
            ).candidate
        self.assertEqual(candidate.state, "blocked")
        self.assertEqual(self.published_keys(), ["PUBLISHED"])


class HarrisFirstImportTests(FirstImportContract, HarrisCandidateContract, TransactionTestCase):
    pass


class BrazosFirstImportTests(FirstImportContract, BrazosCandidateContract, TransactionTestCase):
    pass


class BrazoriaFirstImportTests(FirstImportContract, BrazoriaCandidateContract, TransactionTestCase):
    pass


class HarrisPreparationContractTests(
    PreparationContract, HarrisCandidateContract, TransactionTestCase
):
    pass


class BrazosPreparationContractTests(
    PreparationContract, BrazosCandidateContract, TransactionTestCase
):
    pass
