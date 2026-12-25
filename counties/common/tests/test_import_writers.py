"""County import coordination through real operations and PostgreSQL connections."""

import hashlib
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.db import connection, connections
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
from counties.common.import_writers import (
    FencedWriter,
    WriterConflict,
    fenced_write,
    read_only_source_root,
    reused_source,
    scratch_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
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
        with audited_operation(FAKE_COUNTY, "recovery"):
            self.write(working_source_root(self.root, reuse=False), {"a.zip": "restored"})

        operation = self.run_import()

        self.assertEqual(self.contents(self.copy_of(operation)), self.KEPT)
        self.assertEqual(operation.evidence["reused_from"], {str(self.root): str(prior.pk)})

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

    def _use_archive(self) -> ImportOperation:
        with audited_operation(FAKE_COUNTY, "fixture") as operation:
            warn_of_newer_version(working_source_root(self.root) / "a.zip")
        return operation

    def test_only_a_successful_import_s_download_is_used_again(self):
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

    def test_a_copy_its_own_import_removed_is_no_loss(self):
        self.use_new_root(**{"2025/x.txt": "placed by hand"})
        with audited_operation(FAKE_COUNTY, "fixture"):
            shutil.rmtree(working_source_root(self.root, extracted=True))

        operation = self.run_import(extracted=True)

        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        self.assertEqual(self.contents(self.copy_of(operation)), {"2025/x.txt": "placed by hand"})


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


class RejectedCandidateFileTests(SourceVersionTestCase):
    """An import names the rejected candidate that held its zip, unless one published it since.

    Each case lists the earlier candidates, oldest first (#361).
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
    }

    @staticmethod
    def add_candidate(earlier: Earlier, place: int) -> ImportCandidate:
        now = timezone.now()
        candidate = ImportCandidate.objects.create(
            operation=ImportOperation.objects.create(
                county=earlier.county, intent="earlier", status="completed", finished_at=now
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
