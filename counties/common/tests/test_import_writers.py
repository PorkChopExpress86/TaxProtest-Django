"""County import coordination through real operations and PostgreSQL connections."""

import shutil
import tempfile
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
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
from counties.common.import_writers import (
    FencedWriter,
    WriterConflict,
    fenced_write,
    read_only_source_root,
    reused_source,
    scratch_root,
    working_source_root,
)
from counties.common.models import CountyWriter, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, registered_fake_county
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

    def test_working_sources_outside_an_import_operation_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "source.txt").write_text("shared")
            with self.assertRaises(FencedWriter):
                working_source_root(Path(root))
            self.assertFalse((Path(root) / ".imports").exists())

    def test_reading_sources_in_place_requires_an_active_writer(self):
        for resolve in (read_only_source_root, scratch_root):
            with self.subTest(resolve=resolve.__name__), self.assertRaises(FencedWriter):
                resolve(Path("unused"))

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


class WorkingSourceRootTests(TransactionTestCase):
    BASE = {"a.zip": "a", "b.zip": "b", "c.zip": "c"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "downloads"
        self.root.mkdir()
        for name, text in self.BASE.items():
            (self.root / name).write_text(text)
        self.enterContext(registered_fake_county(source_roots=lambda: (self.root,)))

    def working_copy(self):
        with audited_operation(FAKE_COUNTY, "fixture", actor="operator") as operation:
            working = working_source_root(self.root)
        return operation, working

    def contents(self, working):
        return {path.name: path.read_text() for path in working.iterdir()}

    def test_a_deleted_retained_copy_is_copied_from_the_base_root_again(self):
        prior, retained = self.working_copy()
        shutil.rmtree(retained)
        operation, working = self.working_copy()
        self.assertEqual(working, self.root / ".imports" / str(operation.pk))
        self.assertEqual(self.contents(working), self.BASE)
        self.assertNotIn("reused_from", operation.evidence)
        self.assertEqual(
            operation.warnings,
            [f"Retained sources of {prior.pk} are unavailable; copied the base root"],
        )

    def test_a_tampered_retained_copy_blocks_imports_until_it_is_removed(self):
        prior, retained = self.working_copy()
        (retained / "a.zip").write_text("tampered")
        with self.assertRaisesMessage(RuntimeError, f"changed or are unavailable: {prior.pk}"):
            self.working_copy()
        shutil.rmtree(retained)
        operation, working = self.working_copy()
        self.assertEqual(self.contents(working), self.BASE)
        self.assertNotIn("reused_from", operation.evidence)

    def test_a_copy_that_fails_partway_leaves_no_working_directory(self):
        real_copy2 = shutil.copy2
        copied = []

        def copy2_until_the_disk_fills(source, target, *args, **kwargs):
            if copied:
                raise OSError("No space left on device")
            copied.append(source)
            return real_copy2(source, target, *args, **kwargs)

        with (
            self.assertRaisesMessage(OSError, "No space left on device"),
            patch("shutil.copy2", copy2_until_the_disk_fills),
        ):
            self.working_copy()
        failed = ImportOperation.objects.get(status="failed")
        self.assertFalse((self.root / ".imports" / str(failed.pk)).exists())
        operation, working = self.working_copy()
        self.assertEqual(self.contents(working), self.BASE)
        self.assertEqual(operation.status, "completed")

    def test_a_working_root_names_the_base_root_and_prior_operation_it_reuses(self):
        prior, _ = self.working_copy()
        operation, working = self.working_copy()
        reused = reused_source(operation, working)
        self.assertIsNotNone(reused)
        self.assertEqual(reused.base_root, self.root)
        self.assertEqual(reused.prior.pk, prior.pk)

    def test_a_working_root_copied_from_the_base_root_reuses_nothing(self):
        operation, working = self.working_copy()
        self.assertIsNone(reused_source(operation, working))

    def test_a_path_that_is_not_the_operations_working_root_is_rejected(self):
        prior, retained = self.working_copy()
        operation, working = self.working_copy()
        for path in (self.root, working / "nested", retained):
            with self.subTest(path=path), self.assertRaisesMessage(ValueError, str(operation.pk)):
                reused_source(operation, path)
