"""An import that loses its database session still stores how it ended (#408)."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from django.db import Error, OperationalError, connection

from counties.common.import_audit import audited_operation
from counties.common.import_states import OperationStatus
from counties.common.import_writers import (
    RECOVERED_OPERATION_ERROR,
    fenced_write,
    operation_is_alive,
    recover_writer,
    working_source_root,
    writer_status,
)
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

RECOVERED_WARNING = (
    "The import lost its database session, and its county writer was recovered before it ended"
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

    def test_a_session_that_ends_before_the_reservation_fails_the_import(self):
        with (
            self.assertRaises(Error) as raised,
            session_ends_before("SELECT pg_backend_pid"),
            audited_operation(FAKE_COUNTY, "annual"),
        ):
            self.fail("The import has no county writer")

        operation = ImportOperation.objects.get()
        self.assert_ended(operation, "failed", warnings=(), errors=(str(raised.exception),))
        self.assertEqual(writer_status(FAKE_COUNTY), "Available")
        with self.importing() as following:
            pass
        self.assert_ended(following, "completed", warnings=())

    def test_a_session_that_ends_before_the_operation_is_stored_leaves_no_entry(self):
        for query in ("SELECT pg_advisory_lock(", 'INSERT INTO "data_importoperation"'):
            with self.subTest(query):
                with (
                    self.assertRaisesMessage(
                        OperationalError, "server closed the connection unexpectedly"
                    ),
                    session_ends_before(query),
                    audited_operation(FAKE_COUNTY, "annual"),
                ):
                    self.fail("The import has no stored operation")

                self.assertFalse(ImportOperation.objects.exists())
                self.assertEqual(writer_status(FAKE_COUNTY), "Available")
                with self.importing() as following:
                    pass
                self.assert_ended(following, "completed", warnings=())
                following.delete()

    def test_a_stored_operation_is_alive_until_its_ending_is_stored(self):
        """Another session looks after each query of the import."""
        alive: list[bool] = []

        def look():
            try:
                unfinished = ImportOperation.objects.filter(finished_at__isnull=True)
                alive.extend(operation_is_alive(operation.pk) for operation in unfinished)
            finally:
                connection.close()

        def look_after(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            other = Thread(target=look)
            other.start()
            other.join(60)
            return result

        with connection.execute_wrapper(look_after), self.importing() as operation:
            pass

        self.assert_ended(operation, "completed", warnings=())
        self.assertGreater(len(alive), 1)
        self.assertTrue(all(alive), alive)

    def test_an_interruption_keeps_the_error_of_a_recovery(self):
        with self.assertRaises(KeyboardInterrupt), self.importing() as operation:
            end_session()
            with self.recovered_elsewhere(operation, then_import=False):
                pass
            raise KeyboardInterrupt

        self.assert_ended(
            operation,
            "failed",
            warnings=(RECOVERED_WARNING, "Interrupted (KeyboardInterrupt)"),
            errors=(RECOVERED_OPERATION_ERROR,),
        )
        self.assert_evidence(operation)
        self.assertEqual(writer_status(FAKE_COUNTY), "Available")

    @contextmanager
    def recovered_elsewhere(self, operation: ImportOperation, *, then_import: bool) -> Iterator:
        """Recover the operation's writer from another session, as Django admin does.

        With ``then_import``, another import holds the county until the block ends.
        """
        ready, finish = Event(), Event()

        def work():
            try:
                recover_writer(
                    ImportOperation.objects.get(pk=operation.pk), actor="operator", reason="Lost"
                )
                if then_import:
                    with audited_operation(FAKE_COUNTY, "following"):
                        ready.set()
                        finish.wait(60)
            finally:
                ready.set()
                connection.close()

        worker = Thread(target=work)
        worker.start()
        try:
            self.assertTrue(ready.wait(60))
            yield
        finally:
            finish.set()
            worker.join(60)

    def test_a_writer_recovered_before_the_import_ends_is_not_reported_as_reserved(self):
        for then_import in (False, True):
            with self.subTest(then_import=then_import):
                with self.assertLogs(LOGGER, "WARNING") as logged, ExitStack() as elsewhere:
                    with self.importing() as operation:
                        end_session()
                        elsewhere.enter_context(
                            self.recovered_elsewhere(operation, then_import=then_import)
                        )
                    status = writer_status(FAKE_COUNTY)

                self.assertEqual(
                    [entry.getMessage() for entry in logged.records], [RECOVERED_WARNING]
                )
                self.assert_ended(
                    operation, "completed_with_warnings", warnings=(RECOVERED_WARNING,)
                )
                self.assert_evidence(operation)
                if then_import:
                    following = ImportOperation.objects.get(intent="following")
                    self.assertEqual(status, f"Active writer: {following.pk}")
                    self.assertEqual((following.status, following.errors), ("completed", []))
                else:
                    self.assertEqual(status, "Available")

    def test_an_ending_is_saved_although_reading_the_reservation_fails(self):
        """The session is lost twice: before the release, and again as the reservation is read."""
        with (
            session_ends_before('FROM "data_countywriter"', nth=3),  # taking the writer reads twice
            self.importing() as operation,
        ):
            end_session()

        self.assert_ended(operation, "completed_with_warnings")
        self.assert_evidence(operation)
        self.assert_recovery_required(operation)
