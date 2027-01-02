"""Verified writer recovery is an authorized, audited admin operation."""

import tempfile
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.urls import reverse

from counties.common.county_registry import registration_for
from counties.common.import_writers import (
    FencedWriter,
    RecoveryRejected,
    WriterConflict,
    recover_writer,
    writer_status,
)
from counties.common.models import CountyWriter, ImportAuditEntry, ImportOperation
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisImportPhase,
    HarrisImportRequest,
    HarrisImportStatus,
    HarrisPreview,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import (
    _runtime_settings,
    _write_property_source,
)
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG

STILL_PRESENT = "original database session is still present"


class ImportRecoveryTests(TransactionTestCase):
    def test_fresh_preview_sources_can_be_reused_by_next_preview(self):
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr(
                "real_acct.txt",
                "acct\tstate_class\tsitus_num\tsitus_street\nP100\tA1\t123\tMain\n",
            )
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {}
        response.iter_content.return_value = [payload.getvalue()]
        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(**_runtime_settings(root)),
            patch("requests.Session.get", return_value=response),
            patch("requests.Session.head", return_value=MagicMock(status_code=200)),
        ):
            request = HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                load=HarrisPreview(),
            )
            fresh = run_harris_import(request)
            reused = run_harris_import(
                replace(
                    request,
                    acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                    extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                )
            )
            self.assertTrue(fresh.success)
            self.assertTrue(reused.success)
            self.assertEqual(reused.stages[HarrisImportPhase.LOAD].metrics["records_loaded"], 1)
            user = get_user_model().objects.create_superuser("viewer", password="test")
            self.client.force_login(user)
            detail = self.client.get(
                reverse("admin:data_importoperation_change", args=[reused.operation_id])
            )
            self.assertContains(detail, "reused_from")
            self.assertContains(detail, str(fresh.operation_id))

    def test_recovery_contention_is_blocked_and_audited(self):
        operation = self.interrupted_writer()
        held, release = Event(), Event()
        failures = []

        def hold_reservation():
            try:
                with transaction.atomic():
                    CountyWriter.objects.select_for_update().get(county="harris")
                    held.set()
                    if not release.wait(15):
                        raise TimeoutError("Test did not release reservation")
            except Exception as exc:
                failures.append(exc)
            finally:
                connections.close_all()

        worker = Thread(target=hold_reservation)
        worker.start()
        try:
            self.assertTrue(held.wait(15))
            user = get_user_model().objects.create_superuser("recovery", password="test")
            self.client.force_login(user)
            response = self.client.post(
                reverse("admin:data_importoperation_recover_writer", args=[operation.pk]),
                {"reason": "Investigated uncertain reservation"},
            )
            self.assertContains(response, "writer reservation is busy or unavailable")
        finally:
            release.set()
            worker.join(20)
        self.assertEqual(failures, [])
        detail = self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk]))
        self.assertContains(detail, "Recovery required")
        self.assertContains(detail, "Investigated uncertain reservation")
        self.assertContains(detail, "rejected")

    def test_resumed_download_cannot_overwrite_new_writer_inputs(self):
        interrupted, release = Event(), Event()
        old_database = []
        failures = []
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("real_acct.txt", "acct\tstate_class\nOLD\tA1\n")

        def chunks(**kwargs):
            old_database[0].close()
            interrupted.set()
            if not release.wait(15):
                raise TimeoutError("Test did not release old download")
            yield payload.getvalue()

        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {}
        response.iter_content.side_effect = chunks
        probe = MagicMock(status_code=200)

        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(**_runtime_settings(root)),
            patch("requests.Session.get", return_value=response),
            patch("requests.Session.head", return_value=probe),
        ):
            _write_property_source(root)
            request = HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                load=HarrisApply(refresh_readiness=False, validate_completeness=False),
            )

            def run():
                try:
                    connections["default"].ensure_connection()
                    old_database.append(connections["default"].connection)
                    run_harris_import(request)
                except Exception as exc:
                    failures.append(exc)
                finally:
                    connections.close_all()

            worker = Thread(target=run)
            worker.start()
            try:
                self.assertTrue(interrupted.wait(15))
                with self.assertRaises(WriterConflict) as rejected:
                    run_harris_import(
                        replace(request, acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED)
                    )
                user = get_user_model().objects.create_superuser("recovery", password="test")
                self.client.force_login(user)
                recovery = self.client.post(
                    reverse(
                        "admin:data_importoperation_recover_writer",
                        args=[rejected.exception.operation_id],
                    ),
                    {"reason": "Disconnected acquisition investigated"},
                    follow=True,
                )
                self.assertContains(recovery, "Writer reservation safely released")
                catalog_source = request.plan.select_sources(
                    DEFAULT_HCAD_SOURCE_CATALOG.required_sources()
                )[0]
                current_archive = Path(root) / "downloads" / catalog_source.filename
                new_source = _write_property_source(root, account="NEW")
                new_contents = new_source.read_bytes()
                with zipfile.ZipFile(current_archive, "w") as archive:
                    archive.writestr("real_acct.txt", new_contents)
                new_archive_contents = current_archive.read_bytes()
                current = run_harris_import(
                    replace(
                        request,
                        acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                        extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                        load=HarrisPreview(),
                    )
                )
                self.assertTrue(current.success)
            finally:
                release.set()
                worker.join(20)
            self.assertEqual(current_archive.read_bytes(), new_archive_contents)
            self.assertEqual(new_source.read_bytes(), new_contents)
            self.assertEqual(len(failures), 1)

    def test_resumed_old_execution_cannot_mutate_replacement_sources(self):
        interrupted, release = Event(), Event()
        failures = []

        class DisconnectedReporter:
            def report(self, event):
                connections["default"].close()
                interrupted.set()
                if not release.wait(15):
                    raise TimeoutError("Test did not release interrupted execution")

        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            source = _write_property_source(root)
            request = HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisApply(refresh_readiness=False, validate_completeness=False),
            )

            def run():
                try:
                    run_harris_import(request, reporter=DisconnectedReporter())
                except Exception as exc:
                    failures.append(exc)
                finally:
                    connections.close_all()

            worker = Thread(target=run)
            worker.start()
            try:
                self.assertTrue(interrupted.wait(15))
                with self.assertRaises(WriterConflict) as rejected:
                    run_harris_import(request)
                owner = rejected.exception.operation_id
                user = get_user_model().objects.create_superuser("recovery", password="test")
                self.client.force_login(user)
                response = self.client.post(
                    reverse("admin:data_importoperation_recover_writer", args=[owner]),
                    {"reason": "Investigated disconnected writer"},
                    follow=True,
                )
                self.assertContains(response, "Writer reservation safely released")
                _write_property_source(root, account="P200")
                replacement = run_harris_import(
                    replace(
                        request,
                        load=HarrisApply(
                            refresh_readiness=False,
                            validate_completeness=False,
                        ),
                    )
                )
                # A source-only fixture cannot qualify for property publication.
                self.assertEqual(replacement.status, HarrisImportStatus.BLOCKED)
                self.assertFalse(replacement.wrote_data)
                self.assertIsNotNone(replacement.candidate_id)
            finally:
                release.set()
                worker.join(20)
            self.assertTrue(source.exists(), "Resumed old cleanup removed replacement sources")
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], FencedWriter)
            detail = self.client.get(reverse("admin:data_importoperation_change", args=[owner]))
            self.assertContains(detail, "Investigated disconnected writer")

    def test_task_timeout_cannot_release_a_present_database_session(self):
        operation = ImportOperation.objects.create(county="harris", intent="property-only")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid = cursor.fetchone()[0]
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=pid)
        user = get_user_model().objects.create_superuser("recovery", password="test")
        self.client.force_login(user)
        response = self.client.post(
            reverse("admin:data_importoperation_recover_writer", args=[operation.pk]),
            {"reason": "Task result missing; timeout elapsed"},
        )
        self.assertContains(response, "original database session is still present")
        detail = self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk]))
        self.assertContains(detail, "Recovery required")
        self.assertContains(detail, "rejected")

    def interrupted_writer(self):
        operation = ImportOperation.objects.create(county="harris", intent="property-only")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid = cursor.fetchone()[0]
        connection.close()
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=pid)
        return operation

    def test_authorized_recovery_requires_reason_and_retains_its_audit(self):
        operation = self.interrupted_writer()
        user = get_user_model().objects.create_superuser("recovery operator", password="test")
        self.client.force_login(user)
        url = reverse("admin:data_importoperation_recover_writer", args=[operation.pk])
        self.assertContains(self.client.get(url), "Recovery required")
        self.assertContains(self.client.post(url, {}), "This field is required")
        response = self.client.post(
            url, {"reason": "Disconnected writer investigated"}, follow=True
        )
        self.assertContains(response, "Writer reservation safely released")
        self.client.logout()
        self.client.force_login(user)
        detail = self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk]))
        self.assertContains(detail, "Disconnected writer investigated")
        self.assertContains(detail, "recovery operator")
        self.assertContains(detail, "database session ended")
        self.assertContains(self.client.post(url, {"reason": "Repeated request"}), "Stale recovery")

    def test_staff_view_permission_does_not_authorize_recovery(self):
        operation = self.interrupted_writer()
        user = get_user_model().objects.create_user("viewer", password="test", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="view_importoperation"))
        self.client.force_login(user)
        url = reverse("admin:data_importoperation_recover_writer", args=[operation.pk])
        self.assertEqual(self.client.post(url, {"reason": "Timeout elapsed"}).status_code, 403)
        detail = self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk]))
        self.assertContains(detail, "Recovery required")


class ReusedProcessNumberTests(TransactionTestCase):
    """After a restart of Postgres, another session can have the number of the dead one (#694)."""

    def setUp(self):
        self.session = connections.create_connection("default")
        self.addCleanup(self.session.close)
        with self.session.cursor() as cursor:
            cursor.execute(
                "SELECT pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()"
            )
            self.pid, self.started = cursor.fetchone()
        self.client.force_login(get_user_model().objects.create_superuser("recovery"))

    def stopped_import(self, *, writer_held_at: datetime | None) -> ImportOperation:
        """An import that stopped, and whose process number the other session has now."""
        operation = ImportOperation.objects.create(
            county="harris", intent="property-only", writer_held_at=writer_held_at
        )
        CountyWriter.objects.create(county="harris", operation=operation, backend_pid=self.pid)
        return operation

    def recover_in_admin(self, operation: ImportOperation):
        return self.client.post(
            reverse("admin:data_importoperation_recover_writer", args=[operation.pk]),
            {"reason": "The database restarted"},
            follow=True,
        )

    def assert_refused(self, operation: ImportOperation, explanation: str) -> dict:
        """The admin action refuses, and the county stays reserved. Returns the evidence."""
        self.assertContains(self.recover_in_admin(operation), explanation)
        self.assertIn(str(operation.pk), writer_status("harris"))
        entry = ImportAuditEntry.objects.get(operation=operation, kind="writer_recovery")
        self.assertEqual(entry.result, "rejected")
        self.assertIn(explanation, entry.evidence["explanation"])
        self.assertNotIn("database session ended", entry.evidence)
        return entry.evidence

    def test_a_session_that_started_after_the_import_held_the_writer_is_another_one(self):
        held = self.started - timedelta(minutes=1)
        operation = self.stopped_import(writer_held_at=held)

        response = self.recover_in_admin(operation)

        self.assertContains(response, "Writer reservation safely released")
        self.assertContains(response, held.isoformat())
        self.assertContains(response, self.started.isoformat())
        self.assertEqual(writer_status("harris"), "Available")
        entry = ImportAuditEntry.objects.get(operation=operation, kind="writer_recovery")
        self.assertEqual(
            (entry.result, entry.evidence),
            (
                "released",
                {
                    "database session ended": True,
                    "backend_pid": self.pid,
                    "fenced_operation": str(operation.pk),
                    "writer_held_at": held.isoformat(),
                    "backend_start": self.started.isoformat(),
                },
            ),
        )

    def test_a_session_that_started_before_the_import_held_the_writer_can_be_the_same(self):
        held = self.started + timedelta(minutes=1)

        evidence = self.assert_refused(self.stopped_import(writer_held_at=held), STILL_PRESENT)

        self.assertEqual(evidence["writer_held_at"], held.isoformat())
        self.assertEqual(evidence["backend_start"], self.started.isoformat())

    def test_a_start_that_a_small_clock_difference_can_explain_refuses(self):
        held = self.started - timedelta(seconds=2)

        self.assert_refused(self.stopped_import(writer_held_at=held), STILL_PRESENT)

    def test_an_import_without_a_time_for_its_writer_refuses(self):
        evidence = self.assert_refused(self.stopped_import(writer_held_at=None), STILL_PRESENT)

        self.assertIsNone(evidence["writer_held_at"])

    def test_the_time_is_read_again_and_not_taken_from_the_operation_passed_in(self):
        """An import that does not get the lock takes its time back."""
        operation = self.stopped_import(writer_held_at=self.started - timedelta(minutes=1))
        ImportOperation.objects.update(writer_held_at=None)

        with self.assertRaisesMessage(RecoveryRejected, STILL_PRESENT):
            recover_writer(operation, actor="operator", reason="The database restarted")

    def test_a_session_whose_start_is_not_visible_refuses(self):
        def without_the_right_to_see_it(execute, sql, params, many, context):
            if "pg_stat_activity" not in sql:
                return execute(sql, params, many, context)
            with connection.cursor() as cursor:
                # A role that every Postgres has. It sees the number of a session, not its start.
                cursor.execute("SET LOCAL ROLE pg_signal_backend")
                result = execute(sql, params, many, context)
                cursor.execute("RESET ROLE")
            return result

        operation = self.stopped_import(writer_held_at=self.started - timedelta(minutes=1))
        with connection.execute_wrapper(without_the_right_to_see_it):
            evidence = self.assert_refused(operation, STILL_PRESENT)

        self.assertIsNone(evidence["backend_start"])

    def test_a_session_that_holds_the_lock_of_the_county_refuses_whatever_its_start(self):
        operation = self.stopped_import(writer_held_at=self.started - timedelta(minutes=1))
        with self.session.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_lock(%s)", [registration_for("harris").writer_lock_key]
            )

        self.assert_refused(operation, "writer session still owns the lock")
