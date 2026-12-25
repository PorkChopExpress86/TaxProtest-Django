"""An import that loses its database session still stores how it ended (#408)."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from django.db import OperationalError, connection

from counties.common.import_audit import audited_operation
from counties.common.import_states import OperationStatus
from counties.common.import_writers import fenced_write, working_source_root, writer_status
from counties.common.models import ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, registered_fake_county
from counties.common.tests.lost_session import (
    LOCK_CHECK,
    LOGGER,
    WARNING,
    LostSessionAssertions,
    allow_connections,
    end_session,
    session_ends_before,
)

SLEEP = "counties.common.import_writers.sleep"


class LostSessionTests(LostSessionAssertions):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "source.txt").write_text("source")
        self.enterContext(registered_fake_county(source_roots=lambda: (self.root,)))

    @contextmanager
    def importing(self, saved: OperationStatus | None = None) -> Iterator[ImportOperation]:
        """Run an import that keeps a file and, with ``saved``, commits that status."""
        with audited_operation(FAKE_COUNTY, "annual") as operation:
            self.working = working_source_root(self.root)
            with fenced_write():
                operation.evidence["written"] = True
                if saved is not None:
                    operation.status = saved
                    operation.save()
            yield operation

    def assert_evidence(self, operation: ImportOperation) -> None:
        self.assertTrue(operation.evidence["written"])
        self.assertEqual(
            list(operation.evidence["retained_source_digests"][str(self.working)]), ["source.txt"]
        )

    def test_an_import_whose_work_is_committed_ends_with_a_warning(self):
        with (
            self.assertLogs(LOGGER, "WARNING") as logged,
            session_ends_before(LOCK_CHECK),
            self.importing() as operation,
        ):
            pass

        self.assert_ended(operation, "completed_with_warnings")
        self.assert_evidence(operation)
        self.assertEqual([record.getMessage() for record in logged.records], [WARNING])
        self.assert_recovery_required(operation)

    def test_a_status_that_the_work_saved_stays(self):
        for status in (
            OperationStatus.PREPARED,
            OperationStatus.AWAITING_REVIEW,
            OperationStatus.PUBLISHED,
        ):
            with self.subTest(status):
                with session_ends_before(LOCK_CHECK), self.importing(status) as operation:
                    pass

                self.assert_ended(operation, status)
                self.assert_evidence(operation)
                self.assert_recovery_required(operation)

    def test_a_session_that_ends_during_the_release_leaves_the_writer_reserved(self):
        for query, nth in (
            ("pg_advisory_unlock(%s)", 1),
            ('UPDATE "data_countywriter"', 2),  # the first one reserved it
        ):
            with self.subTest(query):
                with session_ends_before(query, nth=nth), self.importing() as operation:
                    pass

                self.assert_ended(operation, "completed_with_warnings")
                self.assert_evidence(operation)
                self.assert_recovery_required(operation)

    def test_an_import_whose_own_query_meets_the_ended_session_keeps_that_error(self):
        with (
            self.assertRaises(OperationalError) as raised,
            session_ends_before("SELECT 'the import'"),
            self.importing() as operation,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT 'the import'")

        self.assert_ended(operation, "failed", errors=(str(raised.exception),))
        self.assert_evidence(operation)
        self.assert_recovery_required(operation)

    def test_a_session_that_ends_inside_a_transaction_leaves_the_writer_reserved(self):
        """Django drops the dead connection as the transaction ends, before the release."""
        with (
            self.assertRaises(OperationalError) as raised,
            self.importing() as operation,
            fenced_write(),
            connection.cursor() as cursor,
        ):
            end_session()
            cursor.execute("SELECT 1")

        self.assert_ended(operation, "failed", errors=(str(raised.exception),))
        self.assert_evidence(operation)
        self.assert_recovery_required(operation)

    def test_the_ending_is_saved_once_a_restarted_database_is_back(self):
        waits: list[int] = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                allow_connections(True)

        with (
            patch(SLEEP, wait),
            session_ends_before(LOCK_CHECK, refusing=True),
            self.importing() as operation,
        ):
            pass

        self.assertEqual(waits, [1, 1, 1])
        self.assert_ended(operation, "completed_with_warnings")
        self.assert_evidence(operation)
        self.assert_recovery_required(operation)

    def test_a_database_that_stays_away_fails_the_import_after_sixty_tries(self):
        waits: list[int] = []

        def wait(seconds):
            waits.append(seconds)
            self.assertLess(len(waits), 100, "The import waits without an end")

        with (
            patch(SLEEP, wait),
            self.assertRaisesMessage(OperationalError, "not currently accepting connections"),
            session_ends_before(LOCK_CHECK, refusing=True),
            self.importing() as operation,
        ):
            pass

        self.assertEqual(waits, [1] * 59)  # one between two tries
        operation.refresh_from_db()
        self.assertEqual((operation.status, operation.finished_at), ("running", None))
        self.assertEqual(writer_status(FAKE_COUNTY), f"Recovery required: {operation.pk}")

    def test_an_interruption_after_the_publication_is_stored_and_still_raised(self):
        with (
            self.assertRaises(KeyboardInterrupt),
            session_ends_before(LOCK_CHECK),
            self.importing(OperationStatus.PUBLISHED) as operation,
        ):
            raise KeyboardInterrupt

        self.assert_ended(
            operation, "published", warnings=(WARNING, "Interrupted (KeyboardInterrupt)")
        )
        self.assert_evidence(operation)
        self.assert_recovery_required(operation)
