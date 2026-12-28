"""County import coordination through real operations and PostgreSQL connections."""

import tempfile
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import CommandError
from django.db import connections
from django.test import TransactionTestCase
from django.urls import reverse

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.property_import import (
    BrazosPropertyImport,
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
)
from counties.brazos.tests.test_property_import import _stage_complete_pacs_export
from counties.common.import_audit import audited_operation
from counties.common.import_writers import FencedWriter, WriterConflict, county_writer, fenced_write
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tests.test_blocked_candidate_atomicity import WorkerSession
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisImportRequest,
    HarrisImportStatus,
    HarrisPreview,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import (
    _runtime_settings,
    _write_property_source,
    extracted,
)
from counties.harris.source_catalog import HcadSourceId


class ImportWriterTests(TransactionTestCase):
    def test_mutation_outside_an_import_operation_is_rejected(self):
        with self.assertRaises(FencedWriter), fenced_write():
            ImportOperation.objects.create(county="harris", intent="unfenced")
        self.assertFalse(ImportOperation.objects.filter(intent="unfenced").exists())

    def test_competing_acquisition_always_reports_a_durable_owner(self):
        acquired, release = Event(), Event()
        results, failures = [], []

        def pause_database_acquisition(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if "pg_try_advisory_lock" in sql:
                acquired.set()
                if not release.wait(15):
                    raise TimeoutError("Test did not release database acquisition")
            return result

        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            _write_property_source(root)
            request = HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisPreview(),
            )

            def run():
                try:
                    with connections["default"].execute_wrapper(pause_database_acquisition):
                        results.append(run_harris_import(request))
                except Exception as exc:
                    failures.append(exc)
                finally:
                    connections.close_all()

            worker = Thread(target=run)
            worker.start()
            try:
                self.assertTrue(acquired.wait(15))
                with self.assertRaises(WriterConflict) as rejected:
                    run_harris_import(request)
                owner = rejected.exception.operation_id
                self.assertIsInstance(owner, UUID)
            finally:
                release.set()
                worker.join(20)
            self.assertEqual(failures, [])
            self.assertEqual(results[0].operation_id, owner)

    def test_definitively_failed_writer_releases_before_retry(self):
        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(
                BCAD_DOWNLOAD_DIR=str(Path(root) / "downloads"),
                BCAD_EXTRACT_DIR=str(Path(root) / "extracted"),
            ),
        ):
            source = Path(root) / "extracted" / "2026" / "APPRAISAL_INFO.TXT"
            _stage_complete_pacs_export(Path(root), 2026)
            original = source.read_text(encoding="utf-8")
            source.write_text("malformed", encoding="utf-8")
            with self.assertRaises(CommandError):
                BrazosPropertyImport(CadRefreshStage(), None).run(
                    PropertyImportRequest(
                        mode=PropertyImportMode.CAD_RECOVERY,
                        options=RefreshOptions(
                            tax_year=2026, skip_download=True, skip_extract=True
                        ),
                    )
                )
            source.write_text(original, encoding="utf-8")
            result = BrazosPropertyImport(CadRefreshStage(), None).run(
                PropertyImportRequest(
                    mode=PropertyImportMode.CAD_RECOVERY,
                    options=RefreshOptions(
                        tax_year=2026, skip_download=True, skip_extract=True, dry_run=True
                    ),
                )
            )
            self.assertTrue(result.dry_run)

    def test_uncertain_owner_blocks_and_is_prominent_in_admin(self):
        interrupted = ImportOperation.objects.create(
            county="harris", intent="property-only", requested_year=2026
        )
        CountyWriter.objects.create(county="harris", operation=interrupted, backend_pid=None)
        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(
                HCAD_DOWNLOAD_DIR=str(Path(root) / "downloads"),
                HCAD_EXTRACT_DIR=str(Path(root) / "extracted"),
                HCAD_LOG_DIR=str(Path(root) / "logs"),
            ),
        ):
            with self.assertRaises(WriterConflict) as rejected:
                run_harris_import(
                    HarrisImportRequest(
                        plan=HarrisImportPlan.from_legacy_scope("property-only"),
                        acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                        extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                    )
                )
        self.assertEqual(rejected.exception.operation_id, interrupted.pk)
        self.assertTrue(rejected.exception.uncertain)
        user = get_user_model().objects.create_superuser("auditor", password="test")
        self.client.force_login(user)
        response = self.client.get(reverse("admin:data_importoperation_changelist"))
        self.assertContains(response, "Recovery required")
        self.assertContains(response, str(interrupted.pk))

    def test_same_county_rejects_with_owner_while_other_county_runs(self):
        held, release = Event(), Event()
        results, failures = [], []

        class HoldingReporter:
            def report(self, event):
                held.set()
                if not release.wait(15):
                    raise TimeoutError("Test did not release writer")

        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(
                HCAD_DOWNLOAD_DIR=str(Path(root) / "harris" / "downloads"),
                HCAD_EXTRACT_DIR=str(Path(root) / "harris" / "extracted"),
                HCAD_LOG_DIR=str(Path(root) / "logs"),
                BCAD_DOWNLOAD_DIR=str(Path(root) / "brazos" / "downloads"),
                BCAD_EXTRACT_DIR=str(Path(root) / "brazos" / "extracted"),
            ),
        ):
            source = (
                extracted(Path(root) / "harris", HcadSourceId.REAL_ACCOUNT_OWNER) / "real_acct.txt"
            )
            source.parent.mkdir(parents=True)
            source.write_text("acct\tstate_class\nP100\tA1\n", encoding="latin-1")
            _stage_complete_pacs_export(Path(root) / "brazos", 2026)
            request = HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                data_year=2026,
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisApply(
                    refresh_readiness=False,
                    validate_completeness=False,
                ),
            )

            def run():
                try:
                    results.append(run_harris_import(request, reporter=HoldingReporter()))
                except Exception as exc:
                    failures.append(exc)
                finally:
                    connections.close_all()

            worker = Thread(target=run)
            worker.start()
            try:
                self.assertTrue(held.wait(15), "First import never reached held state")
                with self.assertRaises(WriterConflict) as rejected:
                    run_harris_import(request)
                owner = rejected.exception.operation_id
                user = get_user_model().objects.create_superuser("auditor", password="test")
                self.client.force_login(user)
                response = self.client.get(
                    reverse("admin:data_importoperation_change", args=[owner])
                )
                self.assertContains(response, "Active writer")
                other = BrazosPropertyImport(CadRefreshStage(), None).run(
                    PropertyImportRequest(
                        mode=PropertyImportMode.CAD_RECOVERY,
                        options=RefreshOptions(
                            tax_year=2026, skip_download=True, skip_extract=True, dry_run=True
                        ),
                    )
                )
                self.assertTrue(other.dry_run)
            finally:
                release.set()
                worker.join(20)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(results[0].operation_id, owner)
            retried = run_harris_import(request)
            self.assertIs(retried.status, HarrisImportStatus.BLOCKED)
            self.assertFalse(retried.wrote_data)
            self.assertNotEqual(retried.operation_id, owner)


class WriterConflictAdviceTests(TransactionTestCase):
    """Each refusal says what to do, and doing it gets the next import in."""

    def refusal(self, operation: ImportOperation) -> str:
        with self.assertRaises(WriterConflict) as rejected, county_writer(operation):
            self.fail("The county was not refused")
        return str(rejected.exception)

    def test_a_running_import_says_to_wait_and_the_county_is_free_once_it_ends(self):
        running = ImportOperation.objects.create(county="harris", intent="annual")
        refused = ImportOperation.objects.create(county="harris", intent="annual")
        held, release = Event(), Event()
        failures = []

        def run():
            try:
                with county_writer(running):
                    held.set()
                    if not release.wait(15):
                        raise TimeoutError("Test did not release writer")
            except Exception as exc:
                failures.append(exc)
            finally:
                connections.close_all()

        worker = Thread(target=run)
        worker.start()
        try:
            self.assertTrue(held.wait(15), "First import never held the county")
            self.assertEqual(
                self.refusal(refused),
                f"harris: Active writer: {running.pk}; competing import rejected. Another "
                "import, or other work on this county's data, is running, so this one did not "
                "start. Wait until it ends, then try again.",
            )
        finally:
            release.set()
            worker.join(20)
        self.assertEqual(failures, [])
        with county_writer(refused):
            pass

    def test_a_stopped_worker_says_to_recover_the_writer_and_that_frees_the_county(self):
        stopped = ImportOperation.objects.create(county="harris", intent="annual")
        refused = ImportOperation.objects.create(county="harris", intent="annual")
        worker = WorkerSession()
        self.addCleanup(worker.close)
        worker.hold_county_writer(stopped)
        worker.terminate()

        advice = (
            f"harris: Recovery required: {stopped.pk}; competing import rejected. This one did "
            "not start. Try again first. If it is refused again with the same id, that "
            "operation's worker has stopped: open that operation in Django admin, recover the "
            "county writer, then try again."
        )
        self.assertEqual(self.refusal(refused), advice)
        self.assertEqual(self.refusal(refused), advice)

        self.client.force_login(get_user_model().objects.create_superuser("op", password="test"))
        opened = self.client.get(reverse("admin:data_importoperation_change", args=[stopped.pk]))
        recover = reverse("admin:data_importoperation_recover_writer", args=[stopped.pk])
        self.assertContains(opened, recover)
        self.assertEqual(self.client.post(recover, {"reason": "Worker stopped"}).status_code, 302)
        with county_writer(refused):
            pass


class WriterRecoveryLinkTests(TransactionTestCase):
    """Only the page of the operation that a recovery can release offers one (#463)."""

    LINK = "Recover county writer"

    def setUp(self):
        self.holder = ImportOperation.objects.create(county="harris", intent="annual")
        self.other = ImportOperation.objects.create(county="harris", intent="annual")
        self.worker = WorkerSession()
        self.addCleanup(self.worker.close)
        self.client.force_login(get_user_model().objects.create_superuser("op", password="test"))

    def page(self, operation: ImportOperation) -> Any:
        return self.client.get(reverse("admin:data_importoperation_change", args=[operation.pk]))

    def test_only_the_operation_that_holds_a_stopped_writer_has_the_link(self):
        self.worker.hold_county_writer(self.holder)
        self.worker.terminate()

        for operation in (self.holder, self.other):
            self.assertContains(self.page(operation), f"Recovery required: {self.holder.pk}")
        self.assertContains(self.page(self.holder), self.LINK)
        self.assertNotContains(self.page(self.other), self.LINK)

    def test_an_active_writer_has_no_link(self):
        self.worker.hold_county_writer(self.holder)

        for operation in (self.holder, self.other):
            page = self.page(operation)
            self.assertContains(page, f"Active writer: {self.holder.pk}")
            self.assertNotContains(page, self.LINK)

    def test_a_free_writer_has_no_link(self):
        page = self.page(self.holder)

        self.assertContains(page, "Available")
        self.assertNotContains(page, self.LINK)

    def test_a_user_who_may_not_recover_has_no_link(self):
        self.worker.hold_county_writer(self.holder)
        self.worker.terminate()
        viewer = get_user_model().objects.create_user("viewer", password="test", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_importoperation"))
        self.client.force_login(viewer)

        page = self.page(self.holder)

        self.assertContains(page, f"Recovery required: {self.holder.pk}")
        self.assertNotContains(page, self.LINK)


class InterruptedDigestTests(TransactionTestCase):
    """An import reads its files one last time as it ends, also after a first Ctrl-C (#392)."""

    def test_the_next_import_runs_after_an_interruption_of_the_last_reading(self):
        def interrupt(root):
            raise KeyboardInterrupt

        for county in ("harris", "brazos"):
            for interruption in (None, KeyboardInterrupt("first")):
                with (
                    self.subTest(county, interrupted_before=interruption is not None),
                    tempfile.TemporaryDirectory() as root,
                ):
                    with (
                        self.assertRaises(KeyboardInterrupt),
                        patch("counties.common.import_writers.tree_digests", interrupt),
                        audited_operation(county, "fixture") as operation,
                    ):
                        working = Path(root) / ".imports" / str(operation.pk)
                        operation.evidence["working_sources"] = [str(working)]
                        if interruption is not None:
                            raise interruption
                    operation.refresh_from_db()
                    self.assertEqual(
                        (operation.status, operation.errors),
                        ("failed", ["Interrupted (KeyboardInterrupt)"]),
                    )

                    with audited_operation(county, "fixture") as following:
                        pass
                    self.assertEqual(following.status, "completed")
