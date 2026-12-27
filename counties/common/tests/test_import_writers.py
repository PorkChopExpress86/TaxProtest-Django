"""County import coordination through real operations and PostgreSQL connections."""

import hashlib
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import CommandError
from django.db import connection, connections
from django.http import HttpResponse
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.property_import import (
    BrazosPropertyImport,
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
)
from counties.brazos.tests.test_property_import import _stage_complete_pacs_export
from counties.common.import_audit import audited_operation
from counties.common.import_source_selection import _reusable_operations
from counties.common.import_states import CandidateState, LegacyOperationStatus, OperationStatus
from counties.common.import_writers import (
    FencedWriter,
    WriterConflict,
    county_writer,
    fenced_write,
    read_only_source_root,
    reused_source,
    scratch_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.fake_county import FAKE_COUNTY, registered_fake_county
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

    def page(self, operation: ImportOperation) -> HttpResponse:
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


#: Why an import uses an older file than one that a successful import downloaded.
UNAVAILABLE = "a retained copy that held it was unavailable"
NOT_USED_BY_A_RECOVERY = "a recovery import applied since then does not use it"


class SourceVersionTestCase(TransactionTestCase):
    """Runs imports of a fake county, one after another, over base roots an operator changes."""

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            registered_fake_county(
                source_roots=lambda: tuple(path for path in self.temp.iterdir() if path.is_dir())
            )
        )
        self.use_new_root()

    def use_new_root(self, **files: str) -> None:
        """Start a case over: a base root of its own, and no earlier import."""
        ImportCandidate.objects.all().delete()
        ImportOperation.objects.all().delete()
        self.root = Path(tempfile.mkdtemp(dir=self.temp))
        self.write(self.root, files)

    @staticmethod
    def write(root: Path, files: dict[str, str | None]) -> None:
        """Write each file under ``root``, or remove it where the text is ``None``."""
        for name, text in files.items():
            path = root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def run_import(
        self,
        downloads: dict[str, str | None] | None = None,
        *,
        extracted: bool = False,
        fails: bool = False,
        reusable: bool = False,
    ) -> ImportOperation:
        """Run an import that writes ``downloads`` into its copy, then ends as asked."""
        try:
            with audited_operation(FAKE_COUNTY, "fixture") as operation:
                self.write(working_source_root(self.root, extracted=extracted), downloads or {})
                if reusable:
                    operation.evidence["sources_reusable"] = True
                if fails:
                    raise RuntimeError("fixture failure")
        except RuntimeError:
            pass
        return operation

    def _use_archive(self, name: str = "a.zip") -> ImportOperation:
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            warn_of_newer_version(working_source_root(self.root) / name)
        return operation

    def assert_next_imports_say(
        self, reason: str, downloader: ImportOperation, *, lost: ImportOperation | None = None
    ) -> None:
        """The next two imports use the base root's "c old", and say why not the "c new".

        ``downloader`` downloaded "c new". The first of the two also names the ``lost`` copy.
        """
        others = (
            [f"Retained sources of {lost.pk} are unavailable; copied the base root"] if lost else []
        )
        for first in (others, []):
            operation = self._use_archive("c.zip")

            old, new = (
                f"{self.copy_of(each) / 'c.zip'} "
                f"(SHA-256 {hashlib.sha256(content.encode()).hexdigest()})"
                for each, content in ((operation, "c old"), (downloader, "c new"))
            )
            self.assertEqual(
                operation.warnings,
                [
                    *first,
                    f"Using {old}, not {new}, which import {downloader.pk} downloaded later: "
                    f"{reason}",
                ],
            )

    def make_unreadable(self, path: Path) -> None:
        """Take every permission from ``path`` until the test ends."""
        self.addCleanup(path.chmod, path.stat().st_mode)
        path.chmod(0)

    def copy_of(self, operation: ImportOperation) -> Path:
        return self.root / ".imports" / str(operation.pk)

    @staticmethod
    def contents(folder: Path) -> dict[str, str]:
        return {
            str(path.relative_to(folder)): path.read_text()
            for path in folder.rglob("*")
            if path.is_file() and ".imports" not in path.relative_to(folder).parts
        }


class ChangedBaseFileTests(SourceVersionTestCase):
    """A base file changed since the prior import wins; no other one displaces its copy (#318)."""

    BASE = {"a.zip": "a old", "2025/b.zip": "b old"}
    #: What the prior import downloads: a newer version, and an archive the base root lacks.
    DOWNLOADS = {"a.zip": "a new", "2024/c.zip": "c new"}
    KEPT = {"a.zip": "a new", "2025/b.zip": "b old", "2024/c.zip": "c new"}

    #: The operator's changes to the base root, then what the next import starts from.
    CASES: dict[str, tuple[dict[str, str | None], dict[str, str]]] = {
        "nothing changed": ({}, KEPT),
        "a file rewritten as it was": ({"a.zip": "a old"}, KEPT),
        "an unrelated file added": ({"d.zip": "d"}, {**KEPT, "d.zip": "d"}),
        "another file changed": ({"2025/b.zip": "b 2"}, {**KEPT, "2025/b.zip": "b 2"}),
        "another file removed": (
            {"2025/b.zip": None},
            {"a.zip": "a new", "2024/c.zip": "c new"},
        ),
        "the downloaded file replaced": ({"a.zip": "a 2"}, {**KEPT, "a.zip": "a 2"}),
        "the downloaded file replaced by the same version": ({"a.zip": "a new"}, KEPT),
        "the downloaded file removed": (
            {"a.zip": None},
            {"2025/b.zip": "b old", "2024/c.zip": "c new"},
        ),
        "a file added that the import had downloaded": (
            {"2024/c.zip": "c 2"},
            {**KEPT, "2024/c.zip": "c 2"},
        ),
    }

    def test_each_file_comes_from_the_side_that_changed_it_last(self):
        for case, (changes, expected) in self.CASES.items():
            with self.subTest(case):
                self.use_new_root(**self.BASE)
                prior = self.run_import(self.DOWNLOADS)
                self.write(self.root, changes)
                base = self.contents(self.root)

                operation = self.run_import()

                self.assertEqual(self.contents(self.copy_of(operation)), expected)
                self.assertEqual(self.contents(self.copy_of(prior)), self.KEPT)
                self.assertEqual(self.contents(self.root), base)
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(prior.pk)})
                self.assertEqual(
                    operation.evidence["retained_source_digests"],
                    {
                        str(self.copy_of(operation)): {
                            path: hashlib.sha256(text.encode()).hexdigest()
                            for path, text in expected.items()
                        }
                    },
                )

    def test_a_reader_in_place_sees_the_same_files_and_leaves_nothing(self):
        for case, (changes, expected) in self.CASES.items():
            with self.subTest(case):
                self.use_new_root(**self.BASE)
                self.run_import(self.DOWNLOADS)
                self.write(self.root, changes)
                before = {path for path in self.temp.rglob("*")}

                with audited_operation(FAKE_COUNTY, "dry run") as operation:
                    with read_only_source_root(self.root) as folder:
                        self.assertEqual(self.contents(folder), expected)

                self.assertEqual({path for path in self.temp.rglob("*")}, before)
                self.assertNotIn("working_sources", operation.evidence)
                self.assertEqual(operation.warnings, [])

    def test_a_base_root_that_replaced_every_file_reuses_nothing(self):
        self.use_new_root(**{"a.zip": "a old"})
        self.run_import({"a.zip": "a new"})
        self.write(self.root, {"a.zip": "a 2"})

        operation = self.run_import()

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "a 2"})
        self.assertNotIn("reused_from", operation.evidence)

    def test_a_download_survives_a_later_change_to_another_file(self):
        self.use_new_root(**self.BASE)
        self.run_import(self.DOWNLOADS)
        for name in ("d.zip", "e.zip"):
            self.write(self.root, {name: name})
            operation = self.run_import()

        self.assertEqual(
            self.contents(self.copy_of(operation)),
            {**self.KEPT, "d.zip": "d.zip", "e.zip": "e.zip"},
        )

    def test_the_working_copies_of_a_base_root_below_are_not_copied(self):
        self.use_new_root(**{"history/a.zip": "a", "history/.imports/1/a.zip": "a"})
        for change in ({}, {"b.zip": "b"}):
            self.write(self.root, change)
            operation = self.run_import()

            self.assertTrue((self.copy_of(operation) / "history" / "a.zip").is_file())
            self.assertFalse((self.copy_of(operation) / "history" / ".imports").exists())

    def test_a_recovery_s_own_files_do_not_hide_an_earlier_download(self):
        self.use_new_root(**self.BASE)
        prior = self.run_import(self.DOWNLOADS)
        with audited_operation(FAKE_COUNTY, "recovery") as recovery:
            self.write(working_source_root(self.root), {"a.zip": "restored"})
        candidate = ImportCandidate.objects.create(
            operation=recovery, county=FAKE_COUNTY, state="prepared", storage_schema="fixture"
        )

        operation = self.run_import()

        self.assertEqual(self.contents(self.copy_of(operation)), self.KEPT)
        self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(prior.pk)})

        candidate.state, candidate.published_at = "published", timezone.now()
        candidate.save()

        operation = self.run_import()

        self.assertEqual(self.contents(self.copy_of(operation)), {**self.KEPT, "a.zip": "restored"})
        self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(recovery.pk)})

    def test_a_working_root_says_which_files_the_prior_import_supplied(self):
        self.use_new_root(**self.BASE)
        self.run_import(self.DOWNLOADS)
        self.write(self.root, {"2025/b.zip": "b 2"})
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            working = working_source_root(self.root)
            reused = reused_source(operation, working)

            self.assertEqual(
                {name: reused.supplied(working / name) for name in (*self.KEPT, "absent.zip")},
                {"a.zip": True, "2025/b.zip": False, "2024/c.zip": True, "absent.zip": True},
            )


class ExtractedFolderTests(SourceVersionTestCase):
    """Each folder of extracted files is taken whole, so two extractions are never mixed (#318)."""

    def test_a_changed_folder_comes_from_the_base_root_alone(self):
        kept = {"2024/x.txt": "x", "2025/new.txt": "n", "2025/.source-provenance.json": "{}"}
        for case, changes, expected in (
            ("an unrelated folder added", {"2016/o.txt": "o"}, {**kept, "2016/o.txt": "o"}),
            (
                "a file added beside the older extraction",
                {"2025/by hand.txt": "h"},
                {"2024/x.txt": "x", "2025/old.txt": "o", "2025/by hand.txt": "h"},
            ),
            (
                "a file replaced",
                {"2025/old.txt": "o 2"},
                {"2024/x.txt": "x", "2025/old.txt": "o 2"},
            ),
            ("the folder removed", {"2025/old.txt": None}, {"2024/x.txt": "x"}),
        ):
            with self.subTest(case):
                self.use_new_root(**{"2025/old.txt": "o"})
                self.run_import({"2025/old.txt": None, **kept}, extracted=True)
                self.write(self.root, changes)

                operation = self.run_import(extracted=True)

                self.assertEqual(self.contents(self.copy_of(operation)), expected)
                self.assertEqual(operation.warnings, [])


class PriorImportStatusTests(SourceVersionTestCase):
    """Which earlier import's files the next one starts from, by how that import ended (#318)."""

    def setUp(self):
        super().setUp()
        self.cases: dict[str, tuple[bool, Callable[[ImportOperation], None]]] = {
            **{
                status: (True, self._end_as(status))
                for status in (
                    "completed",
                    "completed_with_warnings",
                    "partial",
                    "published",
                    "validated",
                    "prepared",
                    "awaiting_review",
                )
            },
            "failed": (False, self._end_as("failed")),
            "blocked": (False, self._end_as("blocked")),
            "rejected candidate": (False, self._give_candidate("rejected")),
            "superseded candidate": (False, self._give_candidate("superseded")),
            "published candidate": (True, self._give_candidate("published")),
            **{
                f"failed, {state} candidate": (reused, self._fail_with_candidate(state))
                for state, reused in (
                    ("prepared", True),
                    ("awaiting_review", True),
                    ("approved", True),
                    ("published", True),
                    ("blocked", False),
                    ("rejected", False),
                    ("superseded", False),
                )
            },
        }

    @staticmethod
    def _end_as(status: str) -> Callable[[ImportOperation], None]:
        def end(operation: ImportOperation) -> None:
            ImportOperation.objects.filter(pk=operation.pk).update(status=status)

        return end

    @staticmethod
    def _give_candidate(state: str) -> Callable[[ImportOperation], None]:
        def end(operation: ImportOperation) -> None:
            ImportCandidate.objects.create(
                operation=operation, county=FAKE_COUNTY, state=state, storage_schema="fixture"
            )

        return end

    @classmethod
    def _fail_with_candidate(cls, state: str) -> Callable[[ImportOperation], None]:
        """End ``failed``, with a candidate in ``state``."""

        def end(operation: ImportOperation) -> None:
            cls._end_as("failed")(operation)
            cls._give_candidate(state)(operation)

        return end

    def test_every_status_and_candidate_state_has_a_decision(self):
        """A new status or state fails here until someone decides whether it supplies files."""
        unless_rejected_or_superseded = {
            None,
            "preparing",
            "prepared",
            "awaiting_review",
            "blocked",
            "approved",
            "published",
        }
        supplies: dict[str, set[str | None]] = {
            "running": set(),
            "completed": unless_rejected_or_superseded,
            "completed_with_warnings": unless_rejected_or_superseded,
            "partial": unless_rejected_or_superseded,
            "prepared": unless_rejected_or_superseded,
            "blocked": set(),
            "awaiting_review": unless_rejected_or_superseded,
            "published": unless_rejected_or_superseded,
            "already_applied": set(),
            "failed": {"prepared", "awaiting_review", "approved", "published"},
            "validated": unless_rejected_or_superseded,
        }
        candidate_states = unless_rejected_or_superseded | {"rejected", "superseded"}
        self.assertEqual(set(supplies), {*OperationStatus, *LegacyOperationStatus})
        self.assertEqual(candidate_states, {None, *CandidateState})

        without, with_candidate = self.run_import(), self.run_import()
        self._give_candidate("prepared")(with_candidate)
        for status, supplying in supplies.items():
            for state in candidate_states:
                with self.subTest(status=status, candidate=state):
                    operation = with_candidate if state else without
                    self._end_as(status)(operation)
                    ImportCandidate.objects.filter(operation=operation).update(state=state)
                    self.assertEqual(
                        _reusable_operations(FAKE_COUNTY).filter(pk=operation.pk).exists(),
                        state in supplying,
                    )

    def test_how_an_import_ended_decides_whether_its_download_is_used_again(self):
        for case, (reused, end) in self.cases.items():
            with self.subTest(case):
                self.use_new_root(**{"a.zip": "old"})
                self.run_import()
                prior = self.run_import({"a.zip": "new"})
                end(prior)

                operation = self._use_archive()

                used = self.contents(self.copy_of(operation))
                self.assertEqual(used, {"a.zip": "new" if reused else "old"})
                self.assertEqual(len(operation.warnings), 0 if reused else 1)
                if not reused:
                    self.assertIn(str(self.copy_of(prior) / "a.zip"), operation.warnings[0])
                    self.assertIn(str(self.copy_of(operation) / "a.zip"), operation.warnings[0])

    def test_a_failed_import_marked_reusable_supplies_its_download(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import({"a.zip": "new"}, fails=True, reusable=True)
        self.assertEqual(prior.status, "failed")

        operation = self._use_archive()

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "new"})
        self.assertEqual(operation.warnings, [])

    def test_no_warning_unless_a_failed_import_downloaded_another_version_later(self):
        def failed_with_the_same_version():
            self.run_import(fails=True)

        def another_import_downloaded_since():
            self.run_import({"a.zip": "bad"}, fails=True)
            self.run_import({"a.zip": "newest"})

        def operator_replaced_it_since():
            self.run_import({"a.zip": "bad"}, fails=True)
            self.write(self.root, {"a.zip": "chosen"})

        def another_import_downloaded_the_base_version_again():
            self.run_import({"a.zip": "bad"}, fails=True)
            self.run_import({"a.zip": "withdrawn"})
            self.run_import({"a.zip": "old"})

        for change in (
            failed_with_the_same_version,
            another_import_downloaded_since,
            operator_replaced_it_since,
            another_import_downloaded_the_base_version_again,
        ):
            with self.subTest(change.__name__):
                self.use_new_root(**{"a.zip": "old"})
                change()

                self.assertEqual(self._use_archive().warnings, [])

    def test_no_warning_about_a_version_this_import_downloaded_itself(self):
        self.use_new_root(**{"a.zip": "old"})
        self.run_import({"a.zip": "bad"}, fails=True)

        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            archive = working_source_root(self.root) / "a.zip"
            archive.write_text("downloaded now")
            self.assertIsNone(warn_of_newer_version(archive))

        self.assertEqual(operation.warnings, [])

    def test_an_import_that_does_not_use_the_archive_leaves_the_warning_to_one_that_does(self):
        self.use_new_root(**{"a.zip": "old"})
        failed = self.run_import({"a.zip": "new"}, fails=True)
        self.assertEqual(self.run_import().warnings, [])

        self.assertIn(str(failed.pk), self._use_archive().warnings[0])

    def test_a_removed_copy_is_named_even_by_an_import_after_the_next(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import({"a.zip": "new"})
        shutil.rmtree(self.copy_of(prior))
        unavailable = f"Retained sources of {prior.pk} are unavailable; copied the base root"
        self.assertEqual(self.run_import().warnings, [unavailable])

        (warning,) = self._use_archive().warnings

        self.assertIn(str(self.copy_of(prior) / "a.zip"), warning)

    def test_a_removed_copy_of_the_same_version_adds_no_second_warning(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import()
        shutil.rmtree(self.copy_of(prior))

        self.assertEqual(
            self._use_archive().warnings,
            [f"Retained sources of {prior.pk} are unavailable; copied the base root"],
        )

    def test_an_older_file_used_since_a_copy_was_lost_is_reported_with_that_reason(self):
        self.use_new_root(**{"c.zip": "c old"})
        downloader = self.run_import({"c.zip": "c new"})
        follower = self.run_import()
        self.assertEqual(self.contents(self.copy_of(follower)), {"c.zip": "c new"})
        shutil.rmtree(self.copy_of(follower))

        self.assert_next_imports_say(UNAVAILABLE, downloader, lost=follower)

    def test_an_import_that_removed_a_download_is_not_named_as_a_recovery(self):
        self.use_new_root(**{"a.zip": "a", "c.zip": "c old"})
        self.run_import({"c.zip": "c new"})
        follower = self.run_import({"c.zip": None})
        shutil.rmtree(self.copy_of(follower))

        warnings = self._use_archive("c.zip").warnings

        self.assertEqual(len(warnings), 2)
        self.assertNotIn(NOT_USED_BY_A_RECOVERY, warnings[1])

    def test_a_copy_that_cannot_be_read_stops_an_import(self):
        self.use_new_root(**{"a.zip": "old"})
        prior = self.run_import({"a.zip": "new"})
        self.make_unreadable(self.copy_of(prior) / "a.zip")

        with self.assertRaises(PermissionError):
            self.run_import()

    def test_a_copy_its_own_import_removed_is_no_loss(self):
        self.use_new_root(**{"2025/x.txt": "placed by hand"})
        with audited_operation(FAKE_COUNTY, "fixture"):
            shutil.rmtree(working_source_root(self.root, extracted=True))

        operation = self.run_import(extracted=True)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(self.contents(self.copy_of(operation)), {"2025/x.txt": "placed by hand"})

    def test_a_folder_that_an_import_removed_comes_back_when_another_is_added(self):
        self.use_new_root(**{"2025/x.txt": "placed by hand"})
        with audited_operation(FAKE_COUNTY, "fixture"):
            shutil.rmtree(working_source_root(self.root, extracted=True) / "2025")
        self.assertEqual(self.contents(self.copy_of(self.run_import(extracted=True))), {})
        self.write(self.root, {"2024/x.txt": "another"})

        operation = self.run_import(extracted=True)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(
            self.contents(self.copy_of(operation)),
            {"2025/x.txt": "placed by hand", "2024/x.txt": "another"},
        )


class RecoveryStartTests(SourceVersionTestCase):
    """A recovery starts from an import's files, less those of the datasets it replaces (#357)."""

    BASE = {"a.zip": "older", "placed.zip": "second, by hand", "other.zip": "other"}
    FIRST = {"a.zip": "first", "shared.zip": "in both"}
    SECOND = {
        "a.zip": "second",
        "another name.zip": "second b",
        "shared.zip": "in both",
        "placed.zip": "second, by hand",
    }

    def publish(self, files: dict[str, str], **options: Any) -> ImportCandidate:
        """Run an import that downloads ``files``, and publish them as its dataset."""
        return self.make_candidate(self.run_import(files, **options), files, "published")

    def make_candidate(
        self, operation: ImportOperation, files: dict[str, str], state: str
    ) -> ImportCandidate:
        if state == "published":
            ImportCandidate.objects.filter(state="published").update(state="superseded")
        return ImportCandidate.objects.create(
            operation=operation,
            county=FAKE_COUNTY,
            state=state,
            storage_schema=f"fixture_{operation.pk.hex}",
            published_at=timezone.now() if state == "published" else None,
            sources=[
                {
                    "path": str(self.copy_of(operation) / name),
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
                for name, text in files.items()
            ],
        )

    def recover(
        self, restored: ImportCandidate, files: dict[str, str | None] | None = None, **options: Any
    ) -> ImportOperation:
        """Prepare a recovery of ``restored`` that copies ``files`` over those it starts from."""
        evidence = {"source_candidate_id": str(restored.pk), "sources": restored.sources}
        with audited_operation(
            FAKE_COUNTY, "recovery", evidence={"recovery": evidence}
        ) as operation:
            self.write(working_source_root(self.root, **options), files or {})
        return operation

    def test_the_files_of_later_datasets_are_left_out_under_every_name(self):
        self.use_new_root(**self.BASE)
        self.publish({"earlier.zip": "of a dataset before the first"})
        first = self.publish(self.FIRST)
        self.run_import({"history.zip": "only the history import used it"})
        second = self.publish(self.SECOND)

        operation = self.recover(first)

        self.assertEqual(
            self.contents(self.copy_of(operation)),
            {
                "a.zip": "older",
                "other.zip": "other",
                "earlier.zip": "of a dataset before the first",
                "history.zip": "only the history import used it",
                "shared.zip": "in both",
            },
        )
        self.assertEqual(
            operation.evidence["reused_from"], {str(self.root): str(second.operation_id)}
        )
        self.assertEqual(
            operation.evidence["base_sources"][str(self.root)].keys(), self.BASE.keys()
        )

    def test_the_base_root_s_files_of_later_datasets_are_left_out_too(self):
        self.use_new_root(**self.BASE)
        first = self.publish(self.FIRST)
        second = self.publish(self.SECOND)
        shutil.rmtree(self.copy_of(second.operation))

        operation = self.recover(first)

        left = {"a.zip": "older", "other.zip": "other"}
        self.assertEqual(self.contents(self.copy_of(operation)), left)
        self.assertEqual(
            operation.warnings,
            [f"Retained sources of {second.operation_id} are unavailable; copied the base root"],
        )
        evidence = {"source_candidate_id": str(first.pk), "sources": first.sources}
        with (
            audited_operation(FAKE_COUNTY, "recovery", evidence={"recovery": evidence}),
            read_only_source_root(self.root) as folder,
        ):
            self.assertEqual(self.contents(folder), left)

    def test_a_folder_is_left_out_whole_and_one_that_shares_a_small_file_stays(self):
        first_files = {"2025/a.shp": "first", "2025/a.prj": "the same projection"}
        second_files = {"2026/a.shp": "second", "2026/a.prj": "the same projection"}
        self.use_new_root()
        first = self.publish(first_files, extracted=True)
        operation = self.run_import(
            {**second_files, "2026/unrecorded.txt": "beside them"}, extracted=True
        )
        self.make_candidate(operation, second_files, "published")

        operation = self.recover(first, extracted=True)

        self.assertEqual(self.contents(self.copy_of(operation)), first_files)

    def test_a_folder_that_a_recovery_left_out_stays_out_when_another_is_added(self):
        self.use_new_root(**{"2026/x.txt": "second"})
        first = self.publish({"2025/x.txt": "first"}, extracted=True)
        self.publish({"2026/x.txt": "second"}, extracted=True)
        recovery = self.recover(first, extracted=True)
        self.make_candidate(recovery, {"2025/x.txt": "first"}, "published")
        with audited_operation(FAKE_COUNTY, "fixture"):
            shutil.rmtree(working_source_root(self.root, extracted=True) / "2025")
        self.write(self.root, {"2024/x.txt": "another"})

        operation = self.run_import(extracted=True)

        self.assertEqual(self.contents(self.copy_of(operation)), {"2024/x.txt": "another"})

    def test_a_zip_of_a_later_dataset_s_extracted_files_is_left_out(self):
        self.use_new_root()
        projection = "the same projection"
        for name, layer in (("same", "second"), ("another", "SECOND")):
            with zipfile.ZipFile(self.root / f"{name}.zip", "w") as archive:
                archive.writestr("20260811/renamed.shp", layer)
                archive.writestr("20260811/renamed.prj", projection)
        (self.root / "damaged.zip").write_bytes(b"no zip")
        first = self.publish({"first.txt": "first"})
        self.publish({"2026/a.shp": "second", "2026/a.prj": projection})

        copy = self.copy_of(self.recover(first))

        self.assertEqual(
            {str(path.relative_to(copy)) for path in copy.rglob("*") if path.is_file()},
            {"another.zip", "damaged.zip", "first.txt"},
        )

    def test_a_zip_of_extracted_files_that_cannot_be_read_is_left_out_by_their_sizes(self):
        layers = {"same": "second", "of the same sizes": "SECOND", "of other sizes": "another"}
        for case, unreadable, kept in (
            ("a file", "2026/a.shp", {"of other sizes"}),
            ("the folder, as if it was deleted", "2026", set(layers)),
        ):
            with self.subTest(case):
                self.use_new_root()
                for name, layer in layers.items():
                    with zipfile.ZipFile(self.root / f"{name}.zip", "w") as archive:
                        archive.writestr("a.shp", layer)
                        archive.writestr("a.prj", "the same projection")
                first = self.publish({"first.txt": "first"})
                second = self.publish(
                    {"2026/a.shp": "second", "2026/a.prj": "the same projection"}
                ).operation
                self.make_unreadable(self.copy_of(second) / unreadable)

                operation = self.recover(first)

                self.assertEqual(
                    {path.stem for path in self.copy_of(operation).rglob("*") if path.is_file()},
                    kept,
                )
                self.assertEqual(
                    operation.warnings,
                    [f"Retained sources of {second.pk} are unavailable; copied the base root"],
                )

    def test_a_dataset_that_an_earlier_recovery_replaced_is_left_out_too(self):
        placed = {"2026.zip": "second, by hand"}
        for case, again in (("replaced", False), ("published again since", True)):
            with self.subTest(case):
                self.use_new_root(**placed)
                first = self.publish({"2025.zip": "first"})
                self.publish(placed)
                recovery = self.recover(first, {"2025.zip": "first"})
                self.make_candidate(recovery, {"2025.zip": "first"}, "published")
                if again:
                    self.publish(placed)
                third = self.publish({"2025.zip": "third"})
                self.publish({"2026.zip": "fourth"})

                operation = self.recover(third)

                self.assertEqual(
                    self.contents(self.copy_of(operation)),
                    {"2025.zip": "third", **(placed if again else {})},
                )

    def test_datasets_published_before_their_time_was_recorded_count_from_their_creation(self):
        for case, undated in (("both", 2), ("the first", 1)):
            with self.subTest(case):
                self.use_new_root()
                first = self.publish({"a.zip": "first"})
                self.publish({"a.zip": "second", "b.zip": "second b"})
                for candidate in ImportCandidate.objects.order_by("created_at")[:undated]:
                    candidate.published_at = None
                    candidate.save()

                operation = self.recover(first)

                self.assertEqual(self.contents(self.copy_of(operation)), {})

    def test_a_dataset_counts_from_its_publication_not_from_its_creation(self):
        self.use_new_root()
        first = self.publish({"a.zip": "first"})
        self.publish({"b.zip": "second"})
        ImportCandidate.objects.filter(pk=first.pk).update(created_at=timezone.now())

        operation = self.recover(first)

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "first"})

    def test_the_files_of_a_candidate_that_was_never_published_stay(self):
        self.use_new_root()
        first = self.publish({"a.zip": "first"})
        prepared = {"b.zip": "prepared"}
        self.make_candidate(self.run_import(prepared), prepared, "prepared")

        operation = self.recover(first)

        self.assertEqual(
            self.contents(self.copy_of(operation)), {"a.zip": "first", "b.zip": "prepared"}
        )

    def test_finding_the_later_datasets_reads_no_evidence_and_does_not_grow(self):
        counts = []
        for later in (1, 4):
            self.use_new_root()
            first = self.publish({"a.zip": "first"})
            for number in range(later):
                self.publish({"a.zip": f"later {number}"})

            with CaptureQueriesContext(connection) as queries:
                self.recover(first)

            counts.append(len(queries))
            for query in queries:
                selected = query["sql"].split(" FROM ")[0]
                self.assertNotIn('"data_importcandidate"."evidence"', selected)
                if '"data_importoperation"."id"' in selected:
                    self.assertNotIn("data_importcandidate", selected)
        self.assertEqual(counts[0], counts[1])

    def test_a_recovery_supplies_nothing_unless_its_candidate_is_published(self):
        for state in ("prepared", "awaiting_review", "approved", "blocked", "rejected"):
            with self.subTest(state):
                self.use_new_root(**{"a.zip": "older"})
                first = self.publish({"a.zip": "first"})
                second = self.publish({"a.zip": "second"})
                self.make_candidate(self.recover(first, {"a.zip": "first"}), {}, state)

                with audited_operation(FAKE_COUNTY, "fixture") as operation:
                    warn_of_newer_version(working_source_root(self.root) / "a.zip")

                self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "second"})
                self.assertEqual(operation.warnings, [])
                self.assertEqual(
                    operation.evidence["reused_from"], {str(self.root): str(second.operation_id)}
                )

    def test_a_failed_recovery_supplies_its_files_once_its_candidate_is_published(self):
        self.use_new_root(**{"a.zip": "older"})
        first = self.publish({"a.zip": "first"})
        self.publish({"a.zip": "second"})
        recovery = self.recover(first, {"a.zip": "first"})
        ImportOperation.objects.filter(pk=recovery.pk).update(status="failed")
        candidate = self.make_candidate(recovery, {"a.zip": "first"}, "prepared")
        self.assertEqual(self.contents(self.copy_of(self._use_archive())), {"a.zip": "second"})

        ImportCandidate.objects.filter(state="published").update(state="superseded")
        candidate.state, candidate.published_at = "published", timezone.now()
        candidate.save()
        operation = self._use_archive()

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "first"})
        self.assertEqual(operation.warnings, [])
        self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(recovery.pk)})

    def test_a_recovery_hides_no_newer_download_of_a_file_it_did_not_replay(self):
        self.use_new_root(**{"a.zip": "older", "c.zip": "c old"})
        first = self.publish({"a.zip": "first"})
        failed = self.run_import({"c.zip": "c new"}, fails=True)
        self.publish({"a.zip": "second"})
        recovery = self.recover(first, {"a.zip": "first"})
        self.make_candidate(recovery, {"a.zip": "first"}, "published")

        for _ in range(2):
            with audited_operation(FAKE_COUNTY, "fixture") as operation:
                working = working_source_root(self.root)
                self.assertIsNone(warn_of_newer_version(working / "a.zip"))
                warning = warn_of_newer_version(working / "c.zip")

            self.assertIn(str(self.copy_of(failed) / "c.zip"), warning or "")
            self.assertEqual(
                self.contents(self.copy_of(operation)), {"a.zip": "first", "c.zip": "c old"}
            )

    def test_a_recovery_that_recorded_no_base_root_supplies_nothing(self):
        """One prepared before #357 and applied after it."""
        self.use_new_root(**{"a.zip": "older"})
        first = self.publish({"a.zip": "first"})
        self.publish({"a.zip": "second"})
        latest = self.run_import()
        recovery = self.recover(first, {"a.zip": "first"})
        for key in ("base_sources", "reused_from"):
            del recovery.evidence[key]
        recovery.save()
        self.make_candidate(recovery, {"a.zip": "first"}, "published")

        operation = self._use_archive()

        self.assertEqual(self.contents(self.copy_of(operation)), {"a.zip": "second"})
        self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(latest.pk)})
        self.assertEqual(operation.warnings, [])

    def test_a_download_that_an_applied_recovery_does_not_use_is_reported_with_that_reason(self):
        restored = {"a.zip": "first"}
        for case in (
            "between preparing and applying",
            "the same, and the recovery's own copy never read back",
            "loaded by the replaced dataset",
            "loaded by it, and the dataset restored once more",
        ):
            with self.subTest(case):
                self.use_new_root(**{"c.zip": "c old"})
                first = self.publish(restored)
                lost = None
                if case in (
                    "loaded by the replaced dataset",
                    "loaded by it, and the dataset restored once more",
                ):
                    downloader = self.run_import({"c.zip": "c new"})
                    self.make_candidate(self.run_import(), {"c.zip": "c new"}, "published")
                    recovery = self.recover(first, restored)
                else:
                    self.publish({"a.zip": "second"})
                    recovery = self.recover(first, restored)
                    downloader = self.run_import({"c.zip": "c new"})
                if case == "the same, and the recovery's own copy never read back":
                    del recovery.evidence["retained_source_digests"]
                    recovery.save()
                    lost = recovery
                self.make_candidate(recovery, restored, "published")
                if case == "loaded by it, and the dataset restored once more":
                    self.publish({"a.zip": "third"})
                    self.make_candidate(self.recover(first, restored), restored, "published")

                self.assert_next_imports_say(NOT_USED_BY_A_RECOVERY, downloader, lost=lost)

    def test_a_download_that_an_applied_recovery_held_is_reported_as_lost_after_it(self):
        restored = {"a.zip": "first"}
        for case in ("the copy of the import after it", "its own copy, never read back"):
            with self.subTest(case):
                self.use_new_root(**{"c.zip": "c old"})
                first = self.publish(restored)
                self.publish({"a.zip": "second"})
                downloader = self.run_import({"c.zip": "c new"})
                recovery = lost = self.recover(first, restored)
                self.assertEqual(
                    self.contents(self.copy_of(recovery)), {"a.zip": "first", "c.zip": "c new"}
                )
                if case == "its own copy, never read back":
                    del recovery.evidence["retained_source_digests"]
                    recovery.save()
                self.make_candidate(recovery, restored, "published")
                if case == "the copy of the import after it":
                    lost = self.run_import()
                    shutil.rmtree(self.copy_of(lost))

                self.assert_next_imports_say(UNAVAILABLE, downloader, lost=lost)

    def test_a_download_lost_before_a_recovery_was_prepared_is_still_reported_as_lost(self):
        restored = {"a.zip": "first"}
        for case in ("the copy of the import after it", "its own copy"):
            with self.subTest(case):
                self.use_new_root(**{"c.zip": "c old"})
                first = self.publish(restored)
                downloader = self.run_import({"c.zip": "c new"})
                if case == "the copy of the import after it":
                    shutil.rmtree(self.copy_of(self.run_import()))
                    self.assertIn(UNAVAILABLE, self._use_archive("c.zip").warnings[-1])
                else:
                    shutil.rmtree(self.copy_of(downloader))
                recovery = self.recover(first, restored)
                self.make_candidate(recovery, restored, "published")

                self.assert_next_imports_say(UNAVAILABLE, downloader)


@dataclass(frozen=True)
class Listed:
    """One record of a candidate's ``sources``: a file, by its name and text."""

    name: str
    text: str
    inherited: bool = False


#: The zip that every import below uses, as a candidate's own record or an inherited one.
USED = Listed("a.zip", "used")
INHERITED = Listed("a.zip", "used", inherited=True)
REPLACED_IT = (Listed("a.zip", "other"), INHERITED)


@dataclass(frozen=True)
class Earlier:
    """A candidate made before the import, the earlier in a case the older."""

    state: str
    sources: tuple[Listed, ...] = (USED,)
    county: str = FAKE_COUNTY
    #: Its place in the order of publication, when that is not the one it was made in.
    published: float | None = None
    #: The intent of the import that made it.
    intent: str = "earlier"


class RejectedCandidateFileTests(SourceVersionTestCase):
    """An import names the rejected candidate that held its zip, unless one published it since.

    Each case lists the earlier candidates, oldest first (#361). A rejected recovery does not count
    (#410).
    """

    WAITING = ("prepared", "awaiting_review", "approved", "blocked")

    #: The candidates, and the place of the one that the warning names.
    WARNED: dict[str, tuple[tuple[Earlier, ...], int]] = {
        "a rejected one": ((Earlier("rejected"),), 0),
        "the newer of two rejected ones": ((Earlier("rejected"), Earlier("rejected")), 1),
        "a superseded one is older": ((Earlier("superseded"), Earlier("rejected")), 1),
        **{
            f"a newer one is {state}": ((Earlier("rejected"), Earlier(state)), 0)
            for state in WAITING
        },
        **{
            f"a newer {state} one is another county's": (
                (Earlier("rejected"), Earlier(state, county="harris")),
                0,
            )
            for state in ("published", "superseded")
        },
        **{
            f"a newer {state} one had another version": (
                (Earlier("rejected"), Earlier(state, (Listed("a.zip", "other"),))),
                0,
            )
            for state in ("published", "superseded")
        },
        **{
            f"a newer {state} one had replaced the file it inherited": (
                (Earlier("rejected"), Earlier(state, REPLACED_IT)),
                0,
            )
            for state in ("published", "superseded")
        },
        "a newer rejected one only inherited it": (
            (Earlier("rejected"), Earlier("rejected", (INHERITED,))),
            0,
        ),
        "a newer rejected one is a recovery": (
            (Earlier("superseded"), Earlier("rejected"), Earlier("rejected", intent="recovery")),
            1,
        ),
    }

    SILENT: dict[str, tuple[Earlier, ...]] = {
        "no candidate held it": (),
        "a published one is older": (Earlier("published"), Earlier("rejected")),
        "a published one is newer": (Earlier("rejected"), Earlier("published")),
        "a superseded one is newer": (Earlier("rejected"), Earlier("superseded")),
        "a superseded one was made earlier and published later": (
            Earlier("superseded", published=1.5),
            Earlier("rejected"),
        ),
        **{
            f"a newer {state} one inherited it": (
                Earlier("rejected"),
                Earlier(state, (INHERITED,)),
            )
            for state in ("published", "superseded")
        },
        **{f"only a {state} one held it": (Earlier(state),) for state in WAITING},
        "another county's was rejected": (Earlier("rejected", county="harris"),),
        "the rejected one had another version": (Earlier("rejected", (Listed("a.zip", "other"),)),),
        "the rejected one only inherited it": (Earlier("rejected", (INHERITED,)),),
        "the rejected one had replaced it": (Earlier("rejected", REPLACED_IT),),
        "the rejected one is a recovery": (
            Earlier("superseded"),
            Earlier("rejected", intent="recovery"),
        ),
        "a newer superseded one is a recovery": (
            Earlier("rejected"),
            Earlier("superseded", intent="recovery"),
        ),
    }

    @staticmethod
    def add_candidate(earlier: Earlier, place: int) -> ImportCandidate:
        now = timezone.now()
        candidate = ImportCandidate.objects.create(
            operation=ImportOperation.objects.create(
                county=earlier.county, intent=earlier.intent, status="completed", finished_at=now
            ),
            county=earlier.county,
            state=earlier.state,
            storage_schema=f"{earlier.county}_candidate_{uuid4().hex}",
            # Another file comes first, so the zip has to be found by its name.
            sources=[
                {
                    "path": f"/imports/{listed.name}",
                    "sha256": hashlib.sha256(listed.text.encode()).hexdigest(),
                    **({"reference": "inherited"} if listed.inherited else {}),
                }
                for listed in (Listed("b.zip", "b"), *earlier.sources)
            ],
        )

        def day(number: float):
            return now + timedelta(days=number - 10)

        published = None
        if earlier.state in ("published", "superseded"):
            published = day(place if earlier.published is None else earlier.published)
        # ``created_at`` is set when the row is made, so only an update can change it.
        ImportCandidate.objects.filter(pk=candidate.pk).update(
            created_at=day(place), published_at=published
        )
        return candidate

    def use_archive(self) -> tuple[ImportOperation, Path]:
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            archive = working_source_root(self.root) / "a.zip"
            returned = warn_of_newer_version(archive)
        self.assertEqual([returned] if returned else [], operation.warnings)
        return operation, archive

    def using(self, archive: Path) -> str:
        return f"Using {archive} (SHA-256 {hashlib.sha256(b'used').hexdigest()})"

    @staticmethod
    def held_by(candidate: ImportCandidate) -> str:
        return (
            f". Rejected candidate {candidate.pk} held this file, and no published candidate "
            "has since"
        )

    def test_the_rejected_candidate_is_named(self):
        for case, (earlier, named) in self.WARNED.items():
            with self.subTest(case):
                self.use_new_root(**{"a.zip": "used"})
                candidates = [
                    self.add_candidate(candidate, place) for place, candidate in enumerate(earlier)
                ]

                operation, archive = self.use_archive()

                self.assertEqual(
                    operation.warnings, [self.using(archive) + self.held_by(candidates[named])]
                )
                self.assertEqual(operation.status, "completed_with_warnings")

    def test_there_is_no_warning(self):
        for case, earlier in self.SILENT.items():
            with self.subTest(case):
                self.use_new_root(**{"a.zip": "used"})
                for place, candidate in enumerate(earlier):
                    self.add_candidate(candidate, place)

                self.assertEqual(self.use_archive()[0].warnings, [])

    def test_a_later_download_that_is_not_reused_is_in_the_same_warning(self):
        self.use_new_root(**{"a.zip": "used"})
        candidate = self.add_candidate(Earlier("rejected"), 0)
        failed = self.run_import({"a.zip": "bad"}, fails=True)

        operation, archive = self.use_archive()

        newer = self.copy_of(failed) / "a.zip"
        self.assertEqual(
            operation.warnings,
            [
                f"{self.using(archive)}, not {newer} "
                f"(SHA-256 {hashlib.sha256(b'bad').hexdigest()}), which import {failed.pk} "
                "downloaded later: the files of an import that ended failed are not reused"
                + self.held_by(candidate)
            ],
        )

    def test_a_version_that_the_import_did_not_start_from_has_no_warning(self):
        self.use_new_root(**{"a.zip": "old"})
        self.add_candidate(Earlier("rejected"), 0)

        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            archive = working_source_root(self.root) / "a.zip"
            archive.write_text("used")
            self.assertIsNone(warn_of_newer_version(archive))

        self.assertEqual(operation.warnings, [])

    def test_one_query_a_zip_finds_the_candidate_without_reading_evidence(self):
        self.run_import()  # makes the county's writer row, which later imports find
        totals = {}
        for candidates in (1, 5):
            self.use_new_root(**{"a.zip": "used"})
            for place in range(candidates):
                self.add_candidate(Earlier("rejected"), place)

            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(self.use_archive()[0].warnings), 1)

            (asked,) = [query["sql"] for query in queries if "@>" in query["sql"]]
            self.assertNotIn("evidence", asked)
            totals[candidates] = len(queries)
        self.assertEqual(totals[1], totals[5])
