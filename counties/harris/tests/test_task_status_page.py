"""What the admin status page answers once an import task has ended (#374)."""

from functools import partial
from unittest.mock import patch
from uuid import uuid4

from celery import Task
from celery.backends.cache import CacheBackend
from celery.result import AsyncResult
from django.contrib.auth import get_user_model
from django.urls import reverse

from counties.common.models import ImportOperation
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tasks_new import download_hcad_data, extract_hcad_data, run_etl_pipeline
from counties.harris.tests.test_assessment_history_years import HcadSite
from counties.harris.tests.test_import_command_results import (
    RESULT_KEYS,
    VALIDATION_GAP,
    HarrisImportResultTestCase,
)
from counties.harris.tests.test_tasks_new import make_zip_bytes


class TaskStatusPageTests(HcadSite, HarrisImportResultTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_superuser("operator"))

    def finish(self, task: Task, **options):
        """Run ``task`` and store its result as a worker does.

        Returns what the task returned or raised, and what the status page then answers.
        """
        backend = CacheBackend(task.app, url="memory://")
        task_id = str(uuid4())
        with (
            patch.object(task, "_backend", backend),
            patch.object(task, "store_eager_result", True),
            patch("celery.result.AsyncResult", partial(AsyncResult, backend=backend)),
        ):
            ended = task.apply(kwargs=options, task_id=task_id).result
            response = self.client.get(
                reverse("admin:data_downloadrecord_task_status", args=[task_id])
            )
        self.assertEqual(response.status_code, 200)
        answer = response.json()
        self.assertEqual(answer.pop("task_id"), task_id)
        return ended, answer

    def import_files(self, **options):
        return self.finish(run_etl_pipeline, skip_download=True, skip_extract=True, **options)

    def test_an_import_that_fails_its_completeness_check_shows_the_reason(self):
        self.write_full_sources()

        _, answer = self.import_files()

        self.assertEqual(ImportOperation.objects.get().status, "failed")
        self.assertEqual(
            answer,
            {
                "state": "FAILURE",
                "error": f"Authoritative ETL pipeline failed: {VALIDATION_GAP}",
            },
        )

    def test_a_best_effort_import_without_files_shows_the_reason(self):
        ended, answer = self.import_files(strict=False)

        self.assertEqual(ImportOperation.objects.get().status, "failed")
        self.assertIn("required files missing: real_acct.txt", str(ended))
        self.assertEqual(answer, {"state": "FAILURE", "error": str(ended)})

    def assert_succeeded(self, answer, step, returned):
        self.assertEqual(
            answer, {"state": "SUCCESS", "step": step, "result": {"step": step, **returned}}
        )

    def test_a_published_import_shows_everything_the_task_returns(self):
        self.publish_baseline("P100")
        self.write_full_sources()

        returned, answer = self.import_files(validate_contract=False)

        operation, _ = self.finished("published", "published")
        self.assertEqual(set(returned), RESULT_KEYS)
        self.assertEqual(returned["operation_id"], str(operation.pk))
        self.assert_succeeded(answer, "Pipeline completed", returned)

    def test_a_dry_run_shows_everything_the_task_returns(self):
        self.write_full_sources()

        returned, answer = self.import_files(skip_load=True)

        self.assertEqual(ImportOperation.objects.get().intent, "preview")
        self.assertEqual(set(returned), RESULT_KEYS)
        self.assert_succeeded(answer, "Pipeline completed", returned)

    def test_a_held_import_shows_its_notice_and_everything_the_task_returns(self):
        self.write_full_sources()

        returned, answer = self.import_files(validate_contract=False)

        operation, candidate = self.finished("awaiting_review", "awaiting_review")
        self.assertEqual(set(returned), RESULT_KEYS)
        self.assert_succeeded(answer, self.held("awaiting_review", operation, candidate), returned)

    def test_a_download_and_an_extraction_keep_their_counts(self):
        posted = make_zip_bytes("real_acct.txt", "acct\n")
        self.site[self.url(2026, HcadSourceId.REAL_ACCOUNT_OWNER)] = posted

        with self.serving():
            downloaded, download = self.finish(download_hcad_data, data_year=2026)
        extracted, extraction = self.finish(extract_hcad_data)

        self.assertEqual(
            (downloaded["sources_total"], downloaded["sources_success"]),
            (len(DEFAULT_HCAD_SOURCE_CATALOG.required_sources()), 1),
        )
        self.assertEqual(downloaded["bytes_downloaded"], len(posted))
        self.assert_succeeded(download, "Download completed", downloaded)
        self.assertEqual((extracted["archives_success"], extracted["files_extracted"]), (1, 1))
        self.assert_succeeded(extraction, "Extraction completed", extracted)
