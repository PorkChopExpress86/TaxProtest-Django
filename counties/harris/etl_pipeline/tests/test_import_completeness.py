"""A Harris import judged by the Harris completeness check: what it logs, stores and prints."""

import logging
import tempfile
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO

from django.db import connection
from django.test import TransactionTestCase

from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline import (
    HarrisApply,
    HarrisFailurePolicy,
    HarrisImportStatus,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.etl_pipeline.tests.test_import_publication import harris_request
from counties.harris.models import PropertyRecord
from counties.harris.source_catalog import HcadSourceId

IMPORT_LOG = "etl_orchestrator"
VALIDATION_GAP = "Completeness validation failed: Quality Code: only 0.0% populated (1 missing)"
QUALITY_WITHIN_BAND = "⚠ Quality Code: 50.0% populated (1 missing)"
QUALITY_PAST_FLOOR = "✗ Quality Code: only 0.0% populated (1 missing)"


def write_sources_with_a_quality_gap_within_band(root):
    """Two complete accounts, one without a quality code: a passing check with a warning."""
    import geopandas as gpd
    from shapely.geometry import Point

    owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    parcels = extracted(root, HcadSourceId.GIS_PARCELS)
    for directory in (owners, buildings, parcels):
        directory.mkdir(parents=True, exist_ok=True)
    (owners / "real_acct.txt").write_text(
        "acct\tstate_class\ttot_appr_val\nP100\tA1\t250000\nP200\tA1\t260000\n"
    )
    (buildings / "building_res.txt").write_text(
        "acct\tbld_num\tqa_cd\theat_ar\nP100\t1\tC\t1800\nP200\t1\t\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\n"
        "P100\t1\tRMB\t3\nP100\t1\tRMF\t2\nP200\t1\tRMB\t3\nP200\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")
    gpd.GeoDataFrame(
        {"ACCT": ["P100", "P200"]},
        geometry=[Point(3100000, 13800000), Point(3100100, 13800100)],
        crs="EPSG:2278",
    ).to_file(parcels / "parcels.shp")


def write_sources_with_a_coordinate_gap(root):
    """Two complete accounts, only one with a parcel: 50% coordinate coverage."""
    import geopandas as gpd
    from shapely.geometry import Point

    owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    parcels = extracted(root, HcadSourceId.GIS_PARCELS)
    for directory in (owners, buildings, parcels):
        directory.mkdir(parents=True, exist_ok=True)
    (owners / "real_acct.txt").write_text(
        "acct\tstate_class\ttot_appr_val\nP100\tA1\t250000\nP200\tA1\t260000\n"
    )
    (buildings / "building_res.txt").write_text(
        "acct\tbld_num\tqa_cd\theat_ar\nP100\t1\tC\t1800\nP200\t1\tC\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\n"
        "P100\t1\tRMB\t3\nP100\t1\tRMF\t2\nP200\t1\tRMB\t3\nP200\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")
    gpd.GeoDataFrame(
        {"ACCT": ["P100"]}, geometry=[Point(3100000, 13800000)], crs="EPSG:2278"
    ).to_file(parcels / "parcels.shp")


def write_building_sources_without_rooms_for_one_of_two(root):
    """Buildings for two accounts, room fixtures for only the first: P200 is not data-ready."""
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    buildings.mkdir(parents=True, exist_ok=True)
    (buildings / "building_res.txt").write_text(
        "acct\tbld_num\tqa_cd\theat_ar\nP100\t1\tC\t1800\nP200\t1\tC\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\nP100\t1\tRMB\t3\nP100\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")


def publish_two_located_residential_properties():
    for account_number in ("P100", "P200"):
        PropertyRecord.objects.create(
            account_number=account_number,
            address=f"{account_number} MAIN ST",
            state_class="A1",
            is_residential=True,
            latitude=29.7,
            longitude=-95.4,
        )


class HarrisImportCompletenessTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(**_runtime_settings(self.root)))

    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.all():
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def request_judged_for_completeness(self):
        return replace(harris_request(self.root), load=HarrisApply(validate_completeness=True))

    def run_logged(self, request):
        with self.assertLogs(IMPORT_LOG, level=logging.INFO) as logs:
            result = run_harris_import(request)
        return result, logs.records

    def assertLoggedAtInfoOnly(self, records, text):
        levels = {record.levelno for record in records if text in record.getMessage()}
        self.assertEqual(levels, {logging.INFO}, text)

    def test_a_failing_check_logs_its_failure_lines_at_info_and_stores_the_same_error(self):
        result, records = self.run_logged(self.request_judged_for_completeness())

        self.assertEqual(result.status, HarrisImportStatus.FAILED)
        self.assertEqual(result.errors, (VALIDATION_GAP,))
        self.assertLoggedAtInfoOnly(records, QUALITY_PAST_FLOOR)
        self.assertEqual(ImportOperation.objects.get().errors, [VALIDATION_GAP])

    def test_a_best_effort_import_stores_the_failing_check_as_both_error_and_warning(self):
        request = replace(
            self.request_judged_for_completeness(), failure_policy=HarrisFailurePolicy.BEST_EFFORT
        )

        result, records = self.run_logged(request)

        self.assertEqual(result.status, HarrisImportStatus.PARTIAL)
        self.assertEqual(result.errors, (VALIDATION_GAP,))
        operation = ImportOperation.objects.get()
        self.assertEqual(operation.errors, [VALIDATION_GAP])
        self.assertEqual(operation.warnings, [VALIDATION_GAP])
        self.assertLoggedAtInfoOnly(records, QUALITY_PAST_FLOOR)

    def test_within_band_gaps_reach_the_import_log_at_info_and_add_no_stored_warnings(self):
        request = self.request_judged_for_completeness()
        write_sources_with_a_quality_gap_within_band(self.root)

        result, records = self.run_logged(request)

        self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
        self.assertEqual(result.errors, ())
        self.assertEqual(ImportOperation.objects.get().warnings, [])
        self.assertLoggedAtInfoOnly(records, QUALITY_WITHIN_BAND)

    def test_the_check_prints_nothing_to_standard_output(self):
        stdout = StringIO()

        with redirect_stdout(stdout):
            result = run_harris_import(self.request_judged_for_completeness())

        self.assertEqual(result.errors, (VALIDATION_GAP,))
        self.assertEqual(stdout.getvalue(), "")

    def test_a_coordinate_gap_stores_one_failure_at_the_gis_floor(self):
        request = self.request_judged_for_completeness()
        write_sources_with_a_coordinate_gap(self.root)

        result = run_harris_import(request)

        self.assertEqual(result.status, HarrisImportStatus.FAILED)
        self.assertEqual(
            ImportOperation.objects.get().errors,
            [
                "Completeness validation failed: Only 50.00% of residential properties "
                "have coordinates (below 99.0% floor)"
            ],
        )

    def test_a_building_only_import_fails_on_readiness_and_blocks_its_candidate(self):
        publish_two_located_residential_properties()
        request = replace(
            self.request_judged_for_completeness(),
            plan=HarrisImportPlan.from_legacy_scope("building-only"),
        )
        write_building_sources_without_rooms_for_one_of_two(self.root)

        result = run_harris_import(request)

        self.assertEqual(result.status, HarrisImportStatus.FAILED)
        self.assertEqual(
            ImportOperation.objects.get().errors,
            [
                "Completeness validation failed: "
                "1 residential properties are missing bedroom/bathroom data (50.00%) "
                "— exceeds 1.0% tolerance; "
                "1 residential properties are not data-ready (50.00%) "
                "— exceeds 1.0% tolerance"
            ],
        )
        self.assertEqual(ImportCandidate.objects.get().state, "blocked")
