"""Compatibility command contracts for the authoritative Harris ETL path."""

import tempfile
import zipfile
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from counties.common.import_disposition import import_disposition
from counties.common.models import ImportOperation
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisFailurePolicy,
    HarrisPreview,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.tests.damaged_archives import corrupt_member, encrypt_member

NO_REFRESH_NEEDS_SKIP_VALIDATION = (
    "--no-refresh-readiness leaves data-ready flags stale, and stale flags fail the Harris "
    "completeness check's readiness rule. To run without the check, also pass "
    "--skip-contract-validation."
)


class ImportBuildingDataCommandTests(TestCase):
    @patch("counties.harris.management.commands.import_building_data._run_authoritative_import")
    def test_sync_command_builds_one_plan_and_preserves_skip_flags(self, mocked_run):
        operation = ImportOperation.objects.create(
            county="harris", intent="building-only", status="published"
        )
        mocked_run.return_value = (
            {"status": "completed", "operation_id": str(operation.pk)},
            import_disposition(operation, subject="Harris import"),
        )

        call_command(
            "import_building_data",
            skip_download=True,
            with_gis=True,
            no_refresh_readiness=True,
            skip_contract_validation=True,
        )

        mocked_run.assert_called_once()
        _, kwargs = mocked_run.call_args
        self.assertEqual(
            kwargs["plan"],
            HarrisImportPlan.from_stage_flags(
                include_property=False,
                include_building=True,
                include_gis=True,
            ),
        )
        self.assertTrue(kwargs["skip_download"])
        self.assertTrue(kwargs["skip_extract"])
        self.assertFalse(kwargs["refresh_readiness"])
        self.assertFalse(kwargs["validate_contract"])

    @patch("counties.harris.management.commands.import_building_data.run_etl_pipeline.delay")
    def test_async_command_serializes_the_plan_as_a_compatibility_scope(self, mocked_delay):
        mocked_delay.return_value = MagicMock(id="task-123")

        call_command("import_building_data", **{"async": True})

        mocked_delay.assert_called_once_with(
            skip_download=False,
            skip_extract=False,
            scope="building-only",
            strict=True,
            refresh_readiness=True,
            validate_contract=True,
        )

    @patch("counties.harris.management.commands.import_building_data.run_etl_pipeline.delay")
    @patch("counties.harris.management.commands.import_building_data._run_authoritative_import")
    def test_skipping_readiness_alone_is_refused_before_any_work(self, mocked_run, mocked_delay):
        for mode in ({}, {"async": True}):
            with self.subTest(mode=mode):
                with self.assertRaisesMessage(CommandError, NO_REFRESH_NEEDS_SKIP_VALIDATION):
                    call_command("import_building_data", no_refresh_readiness=True, **mode)

        mocked_run.assert_not_called()
        mocked_delay.assert_not_called()

    @patch("counties.harris.management.commands.import_building_data.run_etl_pipeline.delay")
    @patch("counties.harris.management.commands.import_building_data._run_authoritative_import")
    def test_each_flag_controls_only_its_own_setting_on_both_paths(self, mocked_run, mocked_delay):
        operation = ImportOperation.objects.create(
            county="harris", intent="building-only", status="published"
        )
        mocked_run.return_value = (
            {"status": "completed", "operation_id": str(operation.pk)},
            import_disposition(operation, subject="Harris import"),
        )
        mocked_delay.return_value = MagicMock(id="task-123")
        cases = [
            ({}, True, True),
            ({"skip_contract_validation": True}, True, False),
            ({"no_refresh_readiness": True, "skip_contract_validation": True}, False, False),
        ]
        for flags, refresh_readiness, validate_contract in cases:
            for path, mocked in (("sync", mocked_run), ("async", mocked_delay)):
                with self.subTest(flags=flags, path=path):
                    mocked_run.reset_mock()
                    mocked_delay.reset_mock()

                    call_command("import_building_data", **flags, **{"async": path == "async"})

                    mocked.assert_called_once()
                    _, kwargs = mocked.call_args
                    self.assertIs(kwargs["refresh_readiness"], refresh_readiness)
                    self.assertIs(kwargs["validate_contract"], validate_contract)


class ETLPipelineCommandTests(TestCase):
    @patch("counties.harris.management.commands.etl_pipeline.run_harris_import")
    def test_run_translates_legacy_flags_at_the_cli_boundary(self, mocked_import):
        mocked_import.return_value = SimpleNamespace(
            success=True,
            status=SimpleNamespace(value="completed"),
            duration=0.1,
            stages={},
            errors=(),
            operation_id=ImportOperation.objects.create(
                county="harris", intent="preview", status="completed"
            ).pk,
        )

        call_command(
            "etl_pipeline",
            "run",
            "--skip-download",
            "--skip-extract",
            "--dry-run",
            "--allow-partial",
            "--scope",
            "gis-only",
            "--year",
            "2025",
        )

        request = mocked_import.call_args.args[0]
        self.assertEqual(request.plan, HarrisImportPlan.from_legacy_scope("gis-only"))
        self.assertEqual(request.data_year, 2025)
        self.assertIs(request.acquisition, HarrisAcquisitionMode.REUSE_DOWNLOADED)
        self.assertIs(request.extraction, HarrisExtractionMode.REUSE_EXTRACTED)
        self.assertIsInstance(request.load, HarrisPreview)
        self.assertIs(request.failure_policy, HarrisFailurePolicy.BEST_EFFORT)


class ETLPipelineExtractTests(SimpleTestCase):
    """One damaged archive is reported, and the others are still extracted (#276)."""

    def test_a_damaged_archive_does_not_stop_the_others(self):
        archives = {
            "Real_acct_owner": "real_acct.txt",
            "Real_building_land": "building_res.txt",
            "Hearing_files": "arb_hearings_real.txt",
        }
        for damage in (corrupt_member, encrypt_member):
            for flag in ("--validate", "--no-validate"):
                with (
                    self.subTest(damage=damage.__name__, flag=flag),
                    tempfile.TemporaryDirectory() as root,
                    override_settings(
                        HCAD_DOWNLOAD_DIR=f"{root}/downloads",
                        HCAD_EXTRACT_DIR=f"{root}/extracted",
                        HCAD_LOG_DIR=f"{root}/logs",
                    ),
                ):
                    downloads = Path(root) / "downloads"
                    downloads.mkdir()
                    for name, member in archives.items():
                        with zipfile.ZipFile(
                            downloads / f"{name}.zip", "w", zipfile.ZIP_DEFLATED
                        ) as archive:
                            # The other member is written first, so extraction fails part way.
                            archive.writestr("owners.txt", "acct\tname\n1\tOwner\n")
                            archive.writestr(member, "acct\tvalue\n1\t100000\n")
                    damage(downloads / "Real_acct_owner.zip", "real_acct.txt")
                    output = StringIO()

                    with self.assertRaisesMessage(CommandError, "1 extraction(s) failed"):
                        call_command("etl_pipeline", "extract", flag, stdout=output)

                    self.assertIn("✗ Real Account Owner", output.getvalue())
                    extracted = Path(root) / "extracted"
                    self.assertFalse((extracted / "Real_acct_owner").exists())
                    for name in ("Real_building_land", "Hearing_files"):
                        self.assertTrue((extracted / name / archives[name]).is_file())


class StrictIncompleteRunTests(TestCase):
    """A strict run that somehow ends held and incomplete still fails, never exits zero.

    A real strict run ends failed rather than partial, so the partial outcome is simulated.
    """

    def incomplete_result(self):
        operation = ImportOperation.objects.create(
            county="harris",
            intent="full",
            status="partial",
            evidence={"candidate_id": "11111111-2222-3333-4444-555555555555"},
        )
        return SimpleNamespace(
            success=False,
            status=SimpleNamespace(value="partial"),
            duration=0.1,
            stages={},
            errors=(),
            operation_id=operation.pk,
        )

    def assert_fails_without_a_held_notice(self, message, *args):
        output = StringIO()
        with self.assertRaisesMessage(CommandError, message):
            call_command(*args, stdout=output)
        self.assertNotIn("published data unchanged", output.getvalue())

    def test_import_all_data_fails(self):
        with patch(
            "counties.harris.management.commands.import_all_data.run_harris_import",
            return_value=self.incomplete_result(),
        ):
            self.assert_fails_without_a_held_notice(
                "Authoritative modern ETL import failed", "import_all_data", "--skip-download"
            )

    def test_strict_etl_pipeline_run_fails(self):
        with patch(
            "counties.harris.management.commands.etl_pipeline.run_harris_import",
            return_value=self.incomplete_result(),
        ):
            self.assert_fails_without_a_held_notice(
                "Pipeline execution failed", "etl_pipeline", "run", "--skip-download"
            )


class LoadHcadRealAcctCommandTests(TestCase):
    @patch("counties.harris.management.commands.load_hcad_real_acct.run_harris_import")
    def test_command_delegates_property_file_to_authoritative_import(self, mocked_import):
        mocked_import.return_value = SimpleNamespace(
            status=SimpleNamespace(value="completed"),
            wrote_data=True,
            operation_id=ImportOperation.objects.create(
                county="harris", intent="property-only", status="published"
            ).pk,
            candidate_id="candidate-123",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "real_acct.txt"
            filepath.write_text("acct\tstate_class\n", encoding="utf-8")
            call_command(
                "load_hcad_real_acct",
                str(filepath),
                chunk=125,
                limit=2,
                no_truncate=True,
            )

        mocked_import.assert_called_once()
        request = mocked_import.call_args.args[0]
        self.assertEqual(request.plan, HarrisImportPlan.from_legacy_scope("property-only"))
        self.assertIs(request.acquisition, HarrisAcquisitionMode.REUSE_DOWNLOADED)
        self.assertIs(request.extraction, HarrisExtractionMode.REUSE_EXTRACTED)
        self.assertIsInstance(request.load, HarrisApply)
        self.assertTrue(request.load.refresh_readiness)
        self.assertFalse(request.load.validate_completeness)
        self.assertEqual(request.property_file.path, filepath)
        self.assertEqual(request.property_file.batch_size, 125)
        self.assertEqual(request.property_file.limit, 2)
        self.assertTrue(request.property_file.append)
        self.assertEqual(request.origin, "command")
