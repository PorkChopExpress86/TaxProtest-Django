import io
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from counties.common.models import ImportOperation
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisExtractionMode,
    HarrisFailurePolicy,
    HarrisImportStatus,
    HarrisPreview,
)
from counties.harris.etl_pipeline.download import DownloadError
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.models import DownloadRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tasks_new import (
    _run_authoritative_pipeline,
    download_and_extract_hcad,
    download_and_import_building_data,
    download_and_import_gis_data,
    run_etl_pipeline,
)
from counties.harris.tests.hcad_imports import HcadSite


def make_zip_bytes(filename: str = "payload.txt", content: str = "ok") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(filename, content)
    return buffer.getvalue()


class DownloadAndExtractHCADTests(HcadSite, TestCase):
    def setUp(self):
        super().setUp()
        self.mock_datetime = Mock()
        self.mock_datetime.now.return_value = datetime(2026, 4, 12)

    @staticmethod
    def runtime_overrides(tmpdir: str) -> dict[str, str]:
        return {
            "BASE_DIR": tmpdir,
            "HCAD_DOWNLOAD_DIR": str(Path(tmpdir) / "var" / "downloads"),
            "HCAD_EXTRACT_DIR": str(Path(tmpdir) / "var" / "extracted"),
            "HCAD_LOG_DIR": str(Path(tmpdir) / "var" / "logs"),
            "PROJECT_REPORT_DIR": str(Path(tmpdir) / "var" / "reports"),
        }

    def test_download_and_extract_hcad_skips_missing_optional_archive(self):
        for source in DEFAULT_HCAD_SOURCE_CATALOG.all_sources():
            # The parcels fall back to a file without a year, so they are served for this one.
            year = 2026 if source.source_id is HcadSourceId.GIS_PARCELS else 2025
            if source.source_id is not HcadSourceId.REAL_ACCOUNT_OWNERSHIP_HISTORY:
                self.site[self.url(year, source.source_id)] = make_zip_bytes()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(**self.runtime_overrides(tmpdir)),
        ):
            with (
                patch("counties.harris.tasks_new.datetime", self.mock_datetime),
                self.serving(),
            ):
                results = download_and_extract_hcad.run()

            results_by_name = {result["filename"]: result for result in results}

            self.assertIn("Real_acct_ownership_history.zip", results_by_name)
            self.assertTrue(results_by_name["Real_acct_ownership_history.zip"]["skipped"])
            self.assertTrue(results_by_name["Real_acct_ownership_history.zip"]["optional"])
            self.assertIn("/CAMA/2025/", results_by_name["Real_acct_owner.zip"]["url"])
            self.assertTrue(results_by_name["Real_acct_owner.zip"]["extracted"])
            self.assertFalse(
                DownloadRecord.objects.filter(filename="Real_acct_ownership_history.zip").exists()
            )
            self.assertTrue(
                Path(tmpdir, "var", "extracted", "Real_acct_owner", "payload.txt").exists()
            )

    def test_download_and_extract_hcad_raises_for_missing_required_archive(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(**self.runtime_overrides(tmpdir)),
        ):
            with (
                patch("counties.harris.tasks_new.datetime", self.mock_datetime),
                self.serving(),
            ):
                with self.assertRaisesMessage(DownloadError, "Real_acct_owner.zip"):
                    download_and_extract_hcad.run()

        self.assertFalse(DownloadRecord.objects.filter(filename="Real_acct_owner.zip").exists())


class AuthoritativeTaskDelegationTests(TestCase):
    @patch("counties.harris.etl_pipeline.run_harris_import")
    def test_celery_adapter_maps_legacy_flags_to_one_request(self, mocked_import):
        result = Mock(
            success=True,
            status=HarrisImportStatus.COMPLETED,
            errors=(),
            operation_id=ImportOperation.objects.create(
                county="harris", intent="preview", status="completed"
            ).pk,
            candidate_id="candidate-123",
            wrote_data=False,
            already_applied=False,
        )
        result.to_dict.return_value = {"status": "completed"}
        mocked_import.return_value = result

        _run_authoritative_pipeline(
            task_instance=None,
            skip_download=True,
            skip_extract=True,
            skip_load=True,
            data_year=2025,
            scope="building-only",
            strict=False,
        )

        # Serialized result keys are pinned against real runs in test_import_command_results.
        request = mocked_import.call_args.args[0]
        self.assertEqual(request.plan, HarrisImportPlan.from_legacy_scope("building-only"))
        self.assertEqual(request.data_year, 2025)
        self.assertIs(request.acquisition, HarrisAcquisitionMode.REUSE_DOWNLOADED)
        self.assertIs(request.extraction, HarrisExtractionMode.REUSE_EXTRACTED)
        self.assertIsInstance(request.load, HarrisPreview)
        self.assertIs(request.failure_policy, HarrisFailurePolicy.BEST_EFFORT)

    @patch("counties.harris.tasks_new._run_authoritative_pipeline")
    def test_legacy_building_task_delegates_to_building_plan(self, mocked_run):
        mocked_run.return_value = {"status": "completed"}

        result = download_and_import_building_data.run()

        self.assertEqual(result["status"], "completed")
        mocked_run.assert_called_once()
        _, kwargs = mocked_run.call_args
        self.assertEqual(kwargs["plan"], HarrisImportPlan.from_legacy_scope("building-only"))
        self.assertTrue(kwargs["strict"])

    @patch("counties.harris.tasks_new._run_authoritative_pipeline")
    def test_legacy_gis_task_delegates_to_gis_plan(self, mocked_run):
        mocked_run.return_value = {"status": "completed"}

        result = download_and_import_gis_data.run()

        self.assertEqual(result["status"], "completed")
        mocked_run.assert_called_once()
        _, kwargs = mocked_run.call_args
        self.assertEqual(kwargs["plan"], HarrisImportPlan.from_legacy_scope("gis-only"))
        self.assertTrue(kwargs["strict"])

    @patch("counties.harris.tasks_new._run_authoritative_pipeline")
    def test_run_etl_pipeline_propagates_pipeline_failure(self, mocked_run):
        mocked_run.side_effect = RuntimeError("pipeline failed")

        with self.assertRaises(RuntimeError):
            run_etl_pipeline.run()
