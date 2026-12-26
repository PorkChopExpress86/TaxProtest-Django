"""One Import operation: reservation, warnings, and classified status for every county import."""

import logging
from contextlib import closing

from django.db import connection, transaction
from django.test import TransactionTestCase

from counties.common.county_registry import UnknownCounty
from counties.common.import_audit import audited_operation
from counties.common.import_states import OperationStatus
from counties.common.import_writers import WriterConflict, county_writer, fenced_write
from counties.common.models import ImportOperation
from counties.common.tests.fake_county import (
    FAKE_COUNTY,
    FAKE_LOCK_KEY,
    FAKE_LOGGER,
    registered_fake_county,
)


class ImportOperationTests(TransactionTestCase):
    def test_operation_holds_the_county_writer_until_it_ends(self):
        with audited_operation("brazos", "annual", actor="operator") as operation:
            competing = ImportOperation.objects.create(county="brazos", intent="annual")
            with self.assertRaises(WriterConflict), county_writer(competing):
                pass
        operation.refresh_from_db()
        self.assertEqual(operation.status, "completed")
        self.assertIsNotNone(operation.finished_at)
        with county_writer(competing):
            pass

    def test_caller_classification_is_recorded_with_captured_warnings(self):
        with audited_operation("harris", "full") as operation:
            logging.getLogger("etl_orchestrator").warning("Parcel file had duplicate rows")
            operation.status = OperationStatus.AWAITING_REVIEW
        operation.refresh_from_db()
        self.assertEqual(operation.status, "awaiting_review")
        self.assertEqual(operation.warnings, ["Parcel file had duplicate rows"])

    def test_brazos_warnings_are_captured_from_the_brazos_logger(self):
        with audited_operation("brazos", "annual") as operation:
            logging.getLogger("brazos_cad").warning("GIS archive missing a sidecar")
        operation.refresh_from_db()
        self.assertEqual(operation.warnings, ["GIS archive missing a sidecar"])

    def test_status_outside_the_vocabulary_is_rejected(self):
        with self.assertRaises(ValueError), audited_operation("harris", "full") as operation:
            operation.status = "validated"
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")

    def test_failure_before_publication_fails_the_operation_and_is_raised(self):
        with self.assertRaises(OSError), audited_operation("harris", "full") as operation:
            logging.getLogger("etl_orchestrator").warning("Stage warning")
            raise OSError("Download interrupted")
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.errors, ["Download interrupted"])
        self.assertEqual(operation.warnings, ["Stage warning"])

    def test_rolled_back_publication_is_a_failure(self):
        with self.assertRaises(OSError), audited_operation("harris", "full") as operation:
            with fenced_write():
                operation.status = OperationStatus.PUBLISHED
                operation.publication_after = {"candidate_id": "rolled-back"}
                operation.save()
                raise OSError("Final audit failed")
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertIsNone(operation.publication_after)
        self.assertEqual(operation.errors, ["Final audit failed"])

    def test_failure_after_publication_is_a_warning_and_not_raised(self):
        with audited_operation("brazos", "annual") as operation:
            with fenced_write():
                operation.status = OperationStatus.PUBLISHED
                operation.publication_after = {"snapshot_id": 7}
                operation.save()
            raise OSError("Extracted files could not be removed")
        operation.refresh_from_db()
        self.assertEqual(operation.status, "published")
        self.assertEqual(operation.publication_after, {"snapshot_id": 7})
        self.assertEqual(operation.errors, [])
        self.assertEqual(operation.warnings, ["Extracted files could not be removed"])
        self.assertEqual(
            operation.evidence["post_publication_failure"], "Extracted files could not be removed"
        )

    #: A text that PostgreSQL refuses, and how the operation stores it. A lone surrogate is how
    #: Python reads a byte of a file name that is not valid UTF-8.
    UNSTORABLE = "header is ÿþa\x00c\x00, in caf\udce9.txt"
    STORED = r"header is ÿþa\x00c\x00, in caf\udce9.txt"

    def test_a_failure_whose_text_the_database_refuses_is_stored_escaped(self):
        with (
            self.assertRaisesMessage(ValueError, self.UNSTORABLE),
            audited_operation("harris", "full") as operation,
        ):
            raise ValueError(self.UNSTORABLE)
        operation.refresh_from_db()
        self.assertEqual((operation.status, operation.errors), ("failed", [self.STORED]))
        self.assertIsNotNone(operation.finished_at)

    def test_a_warning_that_the_database_refuses_is_stored_escaped_and_once(self):
        with audited_operation("harris", "full") as operation:
            operation.warnings.append(self.UNSTORABLE)
            # No lone surrogate in a log line: a pytest worker cannot send it to the main process.
            for text in ("cut at \x00", r"cut at \x00"):
                logging.getLogger("etl_orchestrator").warning(text)
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.warnings),
            ("completed_with_warnings", [self.STORED, r"cut at \x00"]),
        )
        self.assertIsNotNone(operation.finished_at)

    def test_a_failure_after_publication_that_the_database_refuses_is_stored_escaped(self):
        with audited_operation("brazos", "annual") as operation:
            with fenced_write():
                operation.status = OperationStatus.PUBLISHED
                operation.save()
            raise OSError(self.UNSTORABLE)
        operation.refresh_from_db()
        self.assertEqual((operation.status, operation.warnings), ("published", [self.STORED]))
        self.assertEqual(operation.evidence["post_publication_failure"], self.STORED)
        self.assertIsNotNone(operation.finished_at)

    def test_a_text_that_the_database_can_store_does_not_change(self):
        text = "Año 😀\n\ttab \x01 and a backslash: \\x00 \\udce9"
        with self.assertRaises(ValueError), audited_operation("harris", "full") as operation:
            operation.warnings.append(text)
            raise ValueError(text)
        operation.refresh_from_db()
        self.assertEqual((operation.errors, operation.warnings), ([text], [text]))


class InterruptedOperationTests(TransactionTestCase):
    """An operation that Ctrl-C or a stopped worker ends says so and stays truthful (#392)."""

    def publish(self, operation):
        """Publish as a county does: the status and the identity commit together."""
        with fenced_write():
            operation.status = OperationStatus.PUBLISHED
            operation.publication_after = {"snapshot_id": 7}
            operation.save()

    def test_an_interrupted_operation_is_failed_and_the_interruption_is_raised(self):
        for interruption, error in (
            (KeyboardInterrupt(), "Interrupted (KeyboardInterrupt)"),
            (SystemExit(1), "Interrupted (SystemExit)"),
        ):
            with self.subTest(error):
                with (
                    self.assertRaises(type(interruption)) as raised,
                    audited_operation("harris", "gis_coordinates") as operation,
                ):
                    logging.getLogger("etl_orchestrator").warning("Stage warning")
                    raise interruption
                self.assertIs(raised.exception, interruption)
                operation.refresh_from_db()
                self.assertEqual((operation.status, operation.errors), ("failed", [error]))
                self.assertEqual(operation.warnings, ["Stage warning"])
                self.assertIsNotNone(operation.finished_at)

    def test_a_status_that_was_never_stored_does_not_hide_the_interruption(self):
        with (
            self.assertRaises(KeyboardInterrupt),
            audited_operation("harris", "gis_coordinates") as operation,
        ):
            operation.status = OperationStatus.COMPLETED_WITH_WARNINGS
            raise KeyboardInterrupt
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")

    def test_an_interrupted_publication_that_rolled_back_is_not_published(self):
        with (
            self.assertRaises(KeyboardInterrupt),
            audited_operation("harris", "full") as operation,
            transaction.atomic(),
        ):
            self.publish(operation)
            raise KeyboardInterrupt
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.errors),
            ("failed", ["Interrupted (KeyboardInterrupt)"]),
        )
        self.assertIsNone(operation.publication_after)

    def test_an_interruption_after_publication_is_a_warning_and_still_raised(self):
        with (
            self.assertRaises(KeyboardInterrupt),
            audited_operation("brazos", "annual") as operation,
        ):
            self.publish(operation)
            raise KeyboardInterrupt
        self.assert_published_with(operation, ["Interrupted (KeyboardInterrupt)"])

    def assert_published_with(self, operation, warnings):
        operation.refresh_from_db()
        self.assertEqual(operation.status, "published")
        self.assertEqual(operation.publication_after, {"snapshot_id": 7})
        self.assertEqual((operation.errors, operation.warnings), ([], warnings))
        self.assertIsNotNone(operation.finished_at)

    def test_an_interruption_leaves_when_cleaning_up_after_it_fails(self):
        def clean_up_badly(operation):
            try:
                raise KeyboardInterrupt
            finally:
                raise OSError("Temporary files could not be removed")

        for published in (False, True):
            with self.subTest(published=published):
                with (
                    self.assertRaises(KeyboardInterrupt),
                    audited_operation("brazos", "annual") as operation,
                ):
                    if published:
                        self.publish(operation)
                    clean_up_badly(operation)
                if published:
                    self.assert_published_with(operation, ["Interrupted (KeyboardInterrupt)"])
                else:
                    operation.refresh_from_db()
                    self.assertEqual(
                        (operation.status, operation.errors),
                        ("failed", ["Interrupted (KeyboardInterrupt)"]),
                    )

    def test_a_failure_while_a_generator_closes_is_an_ordinary_one(self):
        def rows():
            try:
                yield 1
            finally:
                raise OSError("Source unreadable")

        with self.assertRaises(OSError), audited_operation("harris", "full") as operation:
            reading = rows()
            next(reading)
            reading.close()
        operation.refresh_from_db()
        self.assertEqual(operation.errors, ["Source unreadable"])

    def test_an_interruption_while_a_failure_is_recorded_claims_no_publication(self):
        """The failure rolled a publication back, and Ctrl-C comes as the record is read."""

        def interrupt(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if waiting and sql.startswith("SELECT") and '"data_importoperation"' in sql:
                waiting.clear()
                raise KeyboardInterrupt
            return result

        waiting: list[bool] = []
        with (
            self.assertRaises(KeyboardInterrupt),
            connection.execute_wrapper(interrupt),
            audited_operation("harris", "full") as operation,
            transaction.atomic(),
        ):
            self.publish(operation)
            waiting.append(True)
            raise OSError("Final audit failed")
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.errors),
            ("failed", ["Interrupted (KeyboardInterrupt)"]),
        )
        self.assertIsNone(operation.publication_after)

    def test_an_interruption_while_a_failure_is_saved_keeps_its_error_once(self):
        interrupted = "Interrupted (KeyboardInterrupt)"
        waiting: list[bool] = []
        for saved, errors, warnings in (
            (False, ["Final audit failed", interrupted], []),
            (True, ["Final audit failed"], [interrupted]),
        ):

            def interrupt(execute, sql, params, many, context, saved=saved):
                if not waiting or not sql.startswith('UPDATE "data_importoperation"'):
                    return execute(sql, params, many, context)
                waiting.clear()
                if saved:
                    execute(sql, params, many, context)
                raise KeyboardInterrupt

            with self.subTest(saved=saved):
                with (
                    self.assertRaises(KeyboardInterrupt),
                    connection.execute_wrapper(interrupt),
                    audited_operation("harris", "full") as operation,
                ):
                    waiting.append(True)
                    raise OSError("Final audit failed")
                operation.refresh_from_db()
                self.assertEqual(
                    (operation.status, operation.errors, operation.warnings),
                    ("failed", errors, warnings),
                )

    def test_a_second_interruption_while_the_first_is_recorded_claims_no_publication(self):
        """The entry then looks like a killed worker's, which the next import ends."""

        def interrupt_reading(execute, sql, params, many, context):
            if sql.startswith("SELECT") and '"data_importoperation"."status"' in sql:
                raise KeyboardInterrupt
            return execute(sql, params, many, context)

        with (
            self.assertRaises(KeyboardInterrupt),
            connection.execute_wrapper(interrupt_reading),
            audited_operation("harris", "full") as operation,
            transaction.atomic(),
        ):
            self.publish(operation)
            raise KeyboardInterrupt
        operation.refresh_from_db()
        self.assertEqual((operation.status, operation.finished_at), ("running", None))
        self.assertIsNone(operation.publication_after)

        with audited_operation("harris", "full"):
            pass
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")

    def test_an_interruption_leaves_although_the_database_session_is_lost(self):
        with (
            closing(connection),  # the next command has a session of its own
            self.assertRaises(KeyboardInterrupt),
            audited_operation("harris", "full") as operation,
        ):
            connection.connection.close()
            raise KeyboardInterrupt
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.errors),
            ("failed", ["Interrupted (KeyboardInterrupt)"]),
        )
        self.assertIsNotNone(operation.finished_at)

    def test_a_database_session_lost_in_a_publication_leaves_no_claim_of_it(self):
        with (
            self.assertRaises(KeyboardInterrupt),
            audited_operation("harris", "full") as operation,
            transaction.atomic(),
        ):
            self.publish(operation)
            connection.connection.close()
            raise KeyboardInterrupt
        operation.refresh_from_db()
        self.assertEqual(
            (operation.status, operation.errors),
            ("failed", ["Interrupted (KeyboardInterrupt)"]),
        )
        self.assertIsNone(operation.publication_after)


class RegisteredCountyOperationTests(TransactionTestCase):
    """A fake third county runs an Import operation from its registration alone (ADR-0022)."""

    def test_an_unregistered_county_is_rejected_before_any_operation_is_recorded(self):
        with self.assertRaises(UnknownCounty), audited_operation(FAKE_COUNTY, "annual"):
            self.fail("An unregistered county must not run")
        self.assertFalse(ImportOperation.objects.exists())

    def test_a_fake_county_runs_under_its_own_lock_beside_a_real_county(self):
        with registered_fake_county():
            with audited_operation(FAKE_COUNTY, "annual") as operation:
                logging.getLogger(FAKE_LOGGER).warning("Travis appraisal roll is late")
                logging.getLogger("etl_orchestrator").warning("Not a Travis warning")
                with fenced_write():
                    operation.evidence["written"] = True
                with audited_operation("harris", "full"):
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT objid FROM pg_locks WHERE locktype = 'advisory' "
                            "AND classid = 0 AND objsubid = 1 AND granted "
                            "AND pid = pg_backend_pid()"
                        )
                        held = sorted(row[0] for row in cursor.fetchall())
        self.assertEqual(held, [742101, FAKE_LOCK_KEY])
        operation.refresh_from_db()
        self.assertEqual(operation.warnings, ["Travis appraisal roll is late"])
        self.assertTrue(operation.evidence["written"])
