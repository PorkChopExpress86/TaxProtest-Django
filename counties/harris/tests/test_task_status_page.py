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
from counties.harris.tasks_new import run_etl_pipeline
from counties.harris.tests.test_import_command_results import (
    VALIDATION_GAP,
    HarrisImportResultTestCase,
)


class TaskStatusPageTests(HarrisImportResultTestCase):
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
