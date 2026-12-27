"""A Harris import judged by the Harris completeness check: what it logs, stores and prints."""

import logging
import tempfile
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO

from django.db import connection
from django.test import TransactionTestCase

from counties.common.import_review import checked_binding
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline import (
    HarrisApply,
    HarrisFailurePolicy,
    HarrisImportStatus,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_completeness import completeness_record
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.etl_pipeline.tests.test_import_publication import (
    add_building_facts,
    harris_request,
)
from counties.harris.models import PropertyRecord
from counties.harris.source_catalog import HcadSourceId
from counties.harris.tests.hcad_imports import UNRECORDED_2026, structural_elements

IMPORT_LOG = "etl_orchestrator"
VALIDATION_GAP = "Completeness validation failed: Quality Code: only 0.0% populated (1 missing)"
QUALITY_WITHIN_BAND = "⚠ Quality Code: 50.0% populated (1 missing)"
QUALITY_PAST_FLOOR = "✗ Quality Code: only 0.0% populated (1 missing)"


def write_condition(buildings, account):
    """Give one home a condition, so that the import does not warn that none has one."""
    rows = [(account, 1, "PCR", "Average")]
    (buildings / "structural_elem1.txt").write_text(structural_elements(rows))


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
        "acct\tbld_num\timpr_tp\tqa_cd\theat_ar\nP100\t1\t1001\tC\t1800\nP200\t1\t1001\t\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\n"
        "P100\t1\tRMB\t3\nP100\t1\tRMF\t2\nP100\t1\tSTY\t1\nP200\t1\tRMB\t3\nP200\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")
    write_condition(buildings, "P100")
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
        "acct\tbld_num\timpr_tp\tqa_cd\theat_ar\nP100\t1\t1001\tC\t1800\nP200\t1\t1001\tC\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\n"
        "P100\t1\tRMB\t3\nP100\t1\tRMF\t2\nP100\t1\tSTY\t1\nP200\t1\tRMB\t3\nP200\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")
    write_condition(buildings, "P100")
    gpd.GeoDataFrame(
        {"ACCT": ["P100"]}, geometry=[Point(3100000, 13800000)], crs="EPSG:2278"
    ).to_file(parcels / "parcels.shp")


def write_building_sources_without_rooms_for_one_of_two(root):
    """Buildings for two accounts, room fixtures for only the first: P200 is not data-ready."""
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    buildings.mkdir(parents=True, exist_ok=True)
    (buildings / "building_res.txt").write_text(
        "acct\tbld_num\timpr_tp\tqa_cd\theat_ar\nP100\t1\t1001\tC\t1800\nP200\t1\t1001\tC\t1900\n"
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\nP100\t1\tRMB\t3\nP100\t1\tRMF\t2\nP100\t1\tSTY\t1\n"
    )
    (buildings / "extra_features.txt").write_text("acct\tbld_num\tcd\nP100\t1\tGAR\n")
    write_condition(buildings, "P100")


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


def write_sources_for_accounts(root, count, *, without_building=()):
    """``count`` complete, located accounts; those in ``without_building`` have no building."""
    import geopandas as gpd
    from shapely.geometry import Point

    accounts = [f"P{number:04d}" for number in range(count)]
    built = [account for account in accounts if account not in without_building]
    owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    parcels = extracted(root, HcadSourceId.GIS_PARCELS)
    for directory in (owners, buildings, parcels):
        directory.mkdir(parents=True, exist_ok=True)
    (owners / "real_acct.txt").write_text(
        "acct\tstate_class\ttot_appr_val\n"
        + "".join(f"{account}\tA1\t250000\n" for account in accounts)
    )
    (buildings / "building_res.txt").write_text(
        "acct\tbld_num\timpr_tp\tqa_cd\theat_ar\n"
        + "".join(f"{account}\t1\t1001\tC\t1800\n" for account in built)
    )
    (buildings / "fixtures.txt").write_text(
        "acct\tbld_num\ttype\tunits\n"
        + "".join(
            f"{account}\t1\tRMB\t3\n{account}\t1\tRMF\t2\n{account}\t1\tSTY\t1\n"
            for account in built
        )
    )
    (buildings / "extra_features.txt").write_text(f"acct\tbld_num\tcd\n{built[0]}\t1\tGAR\n")
    write_condition(buildings, built[0])
    gpd.GeoDataFrame(
        {"ACCT": accounts},
        geometry=[Point(3100000 + 10 * number, 13800000) for number in range(count)],
        crs="EPSG:2278",
    ).to_file(parcels / "parcels.shp")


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
        request = harris_request(self.root)
        add_building_facts(self.root)
        return replace(request, load=HarrisApply(validate_completeness=True))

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
        self.assertEqual(operation.warnings, [*UNRECORDED_2026, VALIDATION_GAP])
        self.assertLoggedAtInfoOnly(records, QUALITY_PAST_FLOOR)

    def test_within_band_gaps_reach_the_import_log_at_info_and_add_no_stored_warnings(self):
        request = self.request_judged_for_completeness()
        write_sources_with_a_quality_gap_within_band(self.root)

        result, records = self.run_logged(request)

        self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
        self.assertEqual(result.errors, ())
        self.assertEqual(ImportOperation.objects.get().warnings, UNRECORDED_2026)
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
        candidate = ImportCandidate.objects.get()
        self.assertEqual(candidate.state, "blocked")
        self.assertIn(
            completeness_record(
                "READINESS",
                "residential properties are not data-ready",
                1,
                2,
                50.0,
                1.0,
                "fail",
            ),
            candidate.evidence["completeness"],
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s",
                [candidate.storage_schema],
            )
            self.assertIsNone(cursor.fetchone())

    def import_accounts(self, count, *, without_building=()):
        request = self.request_judged_for_completeness()
        write_sources_for_accounts(self.root, count, without_building=without_building)
        return run_harris_import(request)

    def test_a_complete_import_stores_no_completeness_warning_and_awaits_review(self):
        result = self.import_accounts(200)

        self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
        self.assertEqual(ImportOperation.objects.get().warnings, UNRECORDED_2026)

    def test_a_within_tolerance_gap_is_recorded_as_evidence_and_changes_nothing_else(self):
        gap = completeness_record(
            "BUILDINGS",
            "residential properties have no active building",
            1,
            200,
            0.5,
            1.0,
            "within_tolerance",
        )

        result = self.import_accounts(200, without_building={"P0199"})

        # The same status and warnings as the complete import above.
        self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
        operation = ImportOperation.objects.get()
        self.assertEqual(operation.warnings, UNRECORDED_2026)
        stored = [
            gap,
            completeness_record(
                "ROOMS",
                "residential properties are missing bedroom/bathroom data",
                1,
                200,
                0.5,
                1.0,
                "within_tolerance",
            ),
            completeness_record(
                "READINESS",
                "residential properties are not data-ready",
                1,
                200,
                0.5,
                1.0,
                "within_tolerance",
            ),
            completeness_record("COMPLETENESS", "Bedrooms", 0, 199, 0.0, 50.0, "pass"),
            completeness_record("COMPLETENESS", "Bathrooms", 0, 199, 0.0, 50.0, "pass"),
            completeness_record("COMPLETENESS", "Quality Code", 0, 199, 0.0, 50.0, "pass"),
            completeness_record("COMPLETENESS", "Heat Area", 0, 199, 0.0, 50.0, "pass"),
            completeness_record(
                "GIS", "residential properties have coordinates", 0, 200, 0.0, 1.0, "pass"
            ),
        ]
        self.assertEqual(ImportCandidate.objects.get().evidence["completeness"], stored)
        self.assertEqual(operation.evidence["completeness"], stored)

    def test_an_import_without_completeness_validation_records_no_completeness(self):
        run_harris_import(harris_request(self.root))

        self.assertNotIn("completeness", ImportCandidate.objects.get().evidence)
        self.assertNotIn("completeness", ImportOperation.objects.get().evidence)

    def test_the_qualification_binding_ignores_the_completeness_records(self):
        self.import_accounts(200, without_building={"P0199"})
        candidate = ImportCandidate.objects.select_related("operation").get()
        with_records = checked_binding(candidate)

        del candidate.evidence["completeness"]
        del candidate.operation.evidence["completeness"]

        self.assertEqual(checked_binding(candidate), with_records)
