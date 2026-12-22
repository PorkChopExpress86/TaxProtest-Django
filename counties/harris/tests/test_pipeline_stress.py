"""Synthetic high-volume pipeline stress test for Harris candidate staging."""

from __future__ import annotations

import tempfile
import time
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from counties.common.models import ImportCandidate
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisExtractionMode,
    HarrisImportRequest,
    HarrisImportStatus,
    HarrisPrepare,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings
from counties.harris.tests.synthetic_sources import write_synthetic_real_acct


class HarrisPipelineStressTests(TransactionTestCase):
    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    # Keep the blocked candidate's schema to count what the load staged.
    @patch("counties.common.candidate_transitions.drop_candidate_schema")
    def test_harris_candidate_staging_under_synthetic_stress(self, _drop):
        record_count = 5000
        request = HarrisImportRequest(
            plan=HarrisImportPlan.from_legacy_scope("property-only"),
            data_year=2026,
            acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
            extraction=HarrisExtractionMode.REUSE_EXTRACTED,
            load=HarrisPrepare(validate_completeness=False),
        )

        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            write_synthetic_real_acct(root, record_count)
            start_time = time.monotonic()
            result = run_harris_import(request)
            duration = time.monotonic() - start_time

            self.assertEqual(result.status, HarrisImportStatus.BLOCKED)
            self.assertIsNotNone(result.candidate_id)
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            self.assertEqual(candidate.state, "blocked")

            with connection.cursor() as cursor:
                cursor.execute(
                    f'SELECT count(*) FROM "{candidate.storage_schema}"."data_propertyrecord"'
                )
                count = cursor.fetchone()[0]
                self.assertEqual(count, record_count)

            self.assertLess(
                duration, 10.0, f"5,000 records staged in {duration:.2f}s, expected <10s"
            )
