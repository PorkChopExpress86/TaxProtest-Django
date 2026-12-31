"""Harris publication through authoritative imports and admin requests."""

import csv
import html
import io
import tempfile
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase
from django.urls import reverse

from counties.common.candidate_lifecycle import apply_candidate, prepare
from counties.common.import_audit import audited_operation
from counties.common.import_writers import WriterConflict, county_writer
from counties.common.models import ImportAuditEntry, ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.common.tests.test_candidate_staging import secondary_indexes
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisImportRequest,
    HarrisImportStatus,
    HarrisPrepare,
    HarrisPreview,
    InvalidHarrisImportRequest,
    run_harris_import,
)
from counties.harris.etl_pipeline.completeness import CompletenessReport
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.orchestrator import harris_candidate_load
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.source_catalog import HcadSourceId


def harris_request(root, key="P100", *, prepare=False):
    """Write one-account sources for ``key`` under ``root`` and return a request for them.

    It overwrites any source files already there, so write custom sources after calling it.
    Stored evidence is pinned from these bytes (ADR-0024), so do not change them. They hold no
    stories, building type or condition, which an import warns about: see ``add_building_facts``.
    """
    import geopandas as gpd
    from shapely.geometry import Point

    owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    parcels = extracted(root, HcadSourceId.GIS_PARCELS)
    for directory in (owners, buildings, parcels):
        directory.mkdir(parents=True, exist_ok=True)
    (owners / "real_acct.txt").write_text(f"acct\tstate_class\ttot_appr_val\n{key}\tA1\t250000\n")
    (buildings / "building_res.txt").write_text(f"acct\tbld_num\theat_ar\n{key}\t1\t1800\n")
    (buildings / "fixtures.txt").write_text(
        f"acct\tbld_num\ttype\tunits\n{key}\t1\tRMB\t3\n{key}\t1\tRMF\t2\n"
    )
    (buildings / "extra_features.txt").write_text(f"acct\tbld_num\tcd\n{key}\t1\tGAR\n")
    gpd.GeoDataFrame({"ACCT": [key]}, geometry=[Point(3100000, 13800000)], crs="EPSG:2278").to_file(
        parcels / "parcels.shp"
    )
    return HarrisImportRequest(
        plan=HarrisImportPlan.from_legacy_scope("full"),
        data_year=2026,
        acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
        extraction=HarrisExtractionMode.REUSE_EXTRACTED,
        load=(HarrisPrepare if prepare else HarrisApply)(validate_completeness=False),
    )


def add_building_facts(root, key="P100"):
    """Give the building of ``harris_request`` these facts, for a test that reads the warnings."""
    buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
    (buildings / "building_res.txt").write_text(
        f"acct\tbld_num\timpr_tp\theat_ar\n{key}\t1\t1001\t1800\n"
    )
    with (buildings / "fixtures.txt").open("a") as fixtures:
        fixtures.write(f"{key}\t1\tSTY\t1\n")
    (buildings / "structural_elem1.txt").write_text(
        f"acct\tbld_num\ttype\tcategory_dscr\n{key}\t1\tPCR\tAverage\n"
    )


def publish_baseline(accounts=("P100",), *, value=None):
    for key in accounts:
        prop = PropertyRecord.objects.create(
            account_number=key,
            address="Old address",
            is_residential=True,
            is_data_ready=True,
            value=value,
            latitude=29.7,
            longitude=-95.4,
        )
        BuildingDetail.objects.create(
            property=prop,
            account_number=key,
            building_number=1,
            bedrooms=3,
            bathrooms=2,
            heat_area=1800,
        )


def exchanging(sql: str, table: str) -> bool:
    """Whether ``sql`` moves a staged ``table`` into production during an exchange."""
    return sql.startswith("ALTER TABLE") and f'"{table}" SET SCHEMA public' in sql


class HarrisPublicationTests(TransactionTestCase):
    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def baseline(self):
        publish_baseline()

    def test_qualified_replacement_publishes_and_repeated_application_is_idempotent(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root)
            result = run_harris_import(request)
            self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
            self.assertTrue(result.wrote_data)
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            self.assertEqual(candidate.state, "published")
            self.assertEqual(PropertyRecord.objects.get().address, "")
            repeated = run_harris_import(replace(request, candidate_id=candidate.pk))
            self.assertTrue(repeated.success)
            self.assertFalse(repeated.wrote_data)
            self.assertTrue(repeated.already_applied)
            self.assertEqual(
                ImportAuditEntry.objects.filter(kind="publication", result="published").count(), 1
            )

    def test_successful_apply_keeps_its_extracted_sources(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            result = run_harris_import(harris_request(root))
            self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
            self.assertTrue(result.wrote_data)
            self.assertTrue(ImportCandidate.objects.get(pk=result.candidate_id).sources)
            for source_id, name in (
                (HcadSourceId.REAL_ACCOUNT_OWNER, "real_acct.txt"),
                (HcadSourceId.REAL_BUILDING_LAND, "building_res.txt"),
                (HcadSourceId.GIS_PARCELS, "parcels.shp"),
            ):
                self.assertTrue((extracted(root, source_id) / name).exists(), name)

    def test_automatic_publication_holds_the_writer_reservation(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            outcomes = []

            def compete():
                close_old_connections()
                try:
                    competing = ImportOperation.objects.create(county="harris", intent="full")
                    with county_writer(competing):
                        outcomes.append("acquired")
                except WriterConflict:
                    outcomes.append("rejected")
                finally:
                    connection.close()

            def during_cutover(execute, sql, params, many, context):
                if exchanging(sql, "data_propertyrecord") and not outcomes:
                    thread = threading.Thread(target=compete)
                    thread.start()
                    thread.join(20)
                return execute(sql, params, many, context)

            with connection.execute_wrapper(during_cutover):
                result = run_harris_import(harris_request(root))

            self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
            self.assertEqual(outcomes, ["rejected"])
            applied = ImportOperation.objects.get(pk=result.operation_id)
            self.assertEqual(applied.status, "published")
            self.assertEqual(applied.candidate.pk, result.candidate_id)

    def test_failed_automatic_publication_is_recorded_as_failed(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):

            def fail(execute, sql, params, many, context):
                if exchanging(sql, "data_propertyrecord"):
                    raise OSError("Publication connection interrupted")
                return execute(sql, params, many, context)

            with connection.execute_wrapper(fail), self.assertRaises(OSError):
                run_harris_import(harris_request(root))

            operation = ImportOperation.objects.get(county="harris", intent="full")
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.errors, ["Publication connection interrupted"])
            self.assertEqual(PropertyRecord.objects.get().address, "Old address")

    def test_gis_refresh_preserves_property_year_in_reports_and_exports(self):
        from decimal import Decimal

        import geopandas as gpd
        from shapely.geometry import Point

        self.client.force_login(
            get_user_model().objects.create_superuser("year-review", password="test")
        )
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = replace(harris_request(root), data_year=2025)
            owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
            buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
            keys = [f"P{number}" for number in range(4)]
            (owners / "real_acct.txt").write_text(
                "acct\tstate_class\ttot_appr_val\n"
                + "".join(f"{key}\tA1\t250000\n" for key in keys)
            )
            (buildings / "building_res.txt").write_text(
                "acct\tbld_num\theat_ar\n" + "".join(f"{key}\t1\t1800\n" for key in keys)
            )
            (buildings / "fixtures.txt").write_text(
                "acct\tbld_num\ttype\tunits\n"
                + "".join(f"{key}\t1\tRMB\t3\n{key}\t1\tRMF\t2\n" for key in keys)
            )
            (buildings / "extra_features.txt").write_text(
                "acct\tbld_num\tcd\n" + "".join(f"{key}\t1\tGAR\n" for key in keys)
            )
            gpd.GeoDataFrame(
                {"ACCT": keys},
                geometry=[Point(3100000 + i, 13800000) for i in range(4)],
                crs="EPSG:2278",
            ).to_file(extracted(root, HcadSourceId.GIS_PARCELS) / "parcels.shp")
            first = run_harris_import(request)
            review = reverse("admin:data_importcandidate_review", args=[first.candidate_id])
            binding = self.client.get(review).context["form"]["binding"].value()
            self.assertEqual(
                self.client.post(
                    review,
                    {"decision": "approved", "reason": "Reviewed source year", "binding": binding},
                ).status_code,
                302,
            )
            self.assertEqual(
                self.client.post(
                    reverse("admin:data_importcandidate_apply", args=[first.candidate_id]),
                    {"reason": "Publish 2025 properties"},
                ).status_code,
                302,
            )
            TaxUnitRate.objects.create(
                county="harris", tax_year=2026, tax_unit_code="A", adopted_rate=Decimal("0.01")
            )
            PropertyJurisdictionExemption.objects.create(
                county="harris",
                tax_year=2026,
                account_number="P0",
                tax_unit_code="A",
                taxable_value=250000,
            )
            refreshed = run_harris_import(
                replace(
                    request, data_year=2026, plan=HarrisImportPlan.from_legacy_scope("gis-only")
                )
            )
            self.assertTrue(refreshed.wrote_data)
            publication = ImportOperation.objects.get(pk=refreshed.operation_id)
            self.assertEqual(publication.publication_after["property_source_year"], 2025)
            report = self.client.get(reverse("protest_analysis", args=["P0"]))
            self.assertEqual(report.context["subject"].tax_year, 2025)
            self.assertEqual(report.context["tax_impact"].tax_year, 2025)
            self.assertNotEqual(report.context["tax_impact"].completeness, "complete")
            exported = self.client.get(reverse("protest_analysis_export", args=["P0"]))
            rows = list(csv.DictReader(io.StringIO(exported.content.decode())))
            self.assertTrue(rows)
            self.assertTrue(all(row["property_source_year"] == "2025" for row in rows))
            pdf = self.client.get(reverse("protest_analysis_pdf", args=["P0"]))
            self.assertIn(b"Property Source Year: 2025", pdf.content)
            current = run_harris_import(replace(request, data_year=2026))
            if current.status is HarrisImportStatus.AWAITING_REVIEW:
                review = reverse("admin:data_importcandidate_review", args=[current.candidate_id])
                binding = self.client.get(review).context["form"]["binding"].value()
                self.assertEqual(
                    self.client.post(
                        review,
                        {
                            "decision": "approved",
                            "reason": "Reviewed 2026 facts",
                            "binding": binding,
                        },
                    ).status_code,
                    302,
                )
                self.assertEqual(
                    self.client.post(
                        reverse("admin:data_importcandidate_apply", args=[current.candidate_id]),
                        {"reason": "Publish 2026 facts"},
                    ).status_code,
                    302,
                )
            self.assertEqual(
                ImportOperation.objects.filter(county="harris", status="published")
                .first()
                .publication_after["property_source_year"],
                2026,
            )
            recovery = reverse("admin:data_importoperation_recover_dataset", args=[publication.pk])
            binding = self.client.get(recovery).context["form"]["binding"].value()
            self.assertEqual(
                self.client.post(
                    recovery, {"reason": "Restore mixed stage years", "binding": binding}
                ).status_code,
                302,
            )
            candidate = ImportOperation.objects.get(origin="admin_recovery").candidate
            self.assertEqual(candidate.evidence["property_source_year"], 2025)
            self.assertEqual(
                self.client.post(
                    reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
                    {"reason": "Restore retained 2025 property facts"},
                ).status_code,
                302,
            )
            report = self.client.get(reverse("protest_analysis", args=["P0"]))
            self.assertEqual(report.context["subject"].tax_year, 2025)
            self.assertNotEqual(report.context["tax_impact"].completeness, "complete")

    def test_a_failure_after_publication_is_a_warning_on_the_result(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            prepared = run_harris_import(harris_request(root, prepare=True))
            apply = replace(harris_request(root), candidate_id=prepared.candidate_id)
            real_apply = apply_candidate

            def publish_then_fail(*args, **kwargs):
                real_apply(*args, **kwargs)
                raise OSError("Reporting failed after publication")

            with patch(
                "counties.harris.etl_pipeline.orchestrator.apply_candidate",
                side_effect=publish_then_fail,
            ):
                applied = run_harris_import(apply)
            self.assertEqual(applied.status, HarrisImportStatus.COMPLETED)
            self.assertTrue(applied.wrote_data)
            self.assertEqual(applied.candidate_id, prepared.candidate_id)
            self.assertEqual(
                ImportCandidate.objects.get(pk=prepared.candidate_id).state, "published"
            )
            operation = ImportOperation.objects.get(pk=applied.operation_id)
            self.assertEqual(operation.status, "published")
            self.assertEqual(
                operation.warnings,
                [
                    "No 2026 assessment history is loaded, so 1 of 1 searchable homes (100.00%) "
                    "do not match the published property values. Load it: python manage.py "
                    "import_assessment_history --start-year 2026 --end-year 2026",
                    "Reporting failed after publication",
                ],
            )
            self.assertEqual(applied.warnings, tuple(operation.warnings))
            self.assertEqual(PropertyRecord.objects.get().address, "")

    def test_preview_and_prepare_cannot_apply_a_candidate(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root, prepare=True)
            result = run_harris_import(request)
            for intent in (HarrisPreview(), HarrisPrepare()):
                with self.subTest(intent=intent), self.assertRaises(InvalidHarrisImportRequest):
                    run_harris_import(
                        replace(request, load=intent, candidate_id=result.candidate_id)
                    )
            self.assertEqual(PropertyRecord.objects.get().address, "Old address")

    def test_first_import_is_published_without_a_review(self):
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            result = run_harris_import(harris_request(root))

            self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            self.assertEqual(candidate.state, "published")
            self.assertEqual(PropertyRecord.objects.get().account_number, "P100")
            self.assertFalse(ImportAuditEntry.objects.filter(kind="coverage_review").exists())

    def test_a_home_that_is_lost_requires_review_then_explicit_admin_apply(self):
        publish_baseline(("LOST",))
        user = get_user_model().objects.create_superuser("operator", password="test")
        self.client.force_login(user)
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            result = run_harris_import(harris_request(root))
            self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            review = reverse("admin:data_importcandidate_review", args=[candidate.pk])
            binding = self.client.get(review).context["form"]["binding"].value()
            self.assertEqual(
                self.client.post(
                    review,
                    {"decision": "approved", "reason": "First import verified", "binding": binding},
                ).status_code,
                302,
            )
            self.assertEqual(PropertyRecord.objects.get().account_number, "LOST")
            apply_url = reverse("admin:data_importcandidate_apply", args=[candidate.pk])
            self.assertEqual(
                self.client.post(apply_url, {"reason": "Apply reviewed candidate"}).status_code, 302
            )
            candidate.refresh_from_db()
            self.assertEqual(candidate.state, "published")
            self.assertEqual(PropertyRecord.objects.get().account_number, "P100")

    def test_review_report_flags_accounts_whose_split_gis_parcels_were_merged(self):
        import geopandas as gpd
        from shapely.geometry import Point

        user = get_user_model().objects.create_superuser("operator", password="test")
        self.client.force_login(user)
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root)
            gpd.GeoDataFrame(
                {"ACCT": ["P100", "P100"]},
                geometry=[Point(3100000, 13800000), Point(3101000, 13800000)],
                crs="EPSG:2278",
            ).to_file(extracted(root, HcadSourceId.GIS_PARCELS) / "parcels.shp")
            result = run_harris_import(request)
            self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
            page = self.client.get(
                reverse("admin:data_importcandidate_review", args=[result.candidate_id])
            )
            self.assertRegex(
                html.unescape(page.content.decode()), r'"merged_accounts": \[\s*"P100"\s*\]'
            )

    def test_database_failure_preserves_previous_rows_and_candidate(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root, prepare=True)
            prepared = run_harris_import(request)

            def fail(execute, sql, params, many, context):
                if exchanging(sql, "data_buildingdetail"):
                    raise OSError("Publication connection interrupted")
                return execute(sql, params, many, context)

            with connection.execute_wrapper(fail), self.assertRaises(OSError):
                run_harris_import(
                    replace(request, load=HarrisApply(), candidate_id=prepared.candidate_id)
                )
            self.assertEqual(PropertyRecord.objects.get().address, "Old address")
            self.assertEqual(BuildingDetail.objects.get().bedrooms, 3)
            self.assertNotEqual(
                ImportCandidate.objects.get(pk=prepared.candidate_id).state, "published"
            )

    def test_apply_rechecks_sources_and_live_reviewer_permission(self):
        reviewer = get_user_model().objects.create_superuser("reviewer", password="test")
        operator = get_user_model().objects.create_superuser("operator", password="test")
        publish_baseline(("LOST",))
        for changed in ("source", "property_year", "permission"):
            with (
                self.subTest(changed=changed),
                tempfile.TemporaryDirectory() as root,
                self.settings(**_runtime_settings(root)),
            ):
                self.client.force_login(reviewer)
                result = run_harris_import(harris_request(root))
                candidate = ImportCandidate.objects.get(pk=result.candidate_id)
                review_url = reverse("admin:data_importcandidate_review", args=[candidate.pk])
                binding = self.client.get(review_url).context["form"]["binding"].value()
                self.assertEqual(
                    self.client.post(
                        review_url,
                        {
                            "decision": "approved",
                            "reason": "First import verified",
                            "binding": binding,
                        },
                    ).status_code,
                    302,
                )
                if changed == "source":
                    Path(candidate.sources[0]["path"]).write_text("changed")
                    expected = "Retained source changed"
                elif changed == "property_year":
                    candidate.evidence["property_source_year"] = 2025
                    candidate.save(update_fields=["evidence"])
                    expected = "Approved qualification changed"
                else:
                    reviewer.is_superuser = False
                    reviewer.save()
                    expected = "permission is no longer valid"
                self.client.force_login(operator)
                response = self.client.post(
                    reverse("admin:data_importcandidate_apply", args=[candidate.pk]),
                    {"reason": "Apply reviewed candidate"},
                    follow=True,
                )
                self.assertContains(response, expected)
                self.assertEqual(PropertyRecord.objects.get().account_number, "LOST")

    def test_a_property_only_task_reports_staging_and_preserves_published_data(self):
        from counties.harris.tasks_new import run_etl_pipeline

        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            harris_request(root)
            with patch.object(run_etl_pipeline, "update_state") as status:
                result = run_etl_pipeline.run(
                    skip_download=True,
                    skip_extract=True,
                    data_year=2026,
                    scope="property-only",
                    validate_contract=False,
                )
                self.assertIn("published data unchanged", status.call_args.kwargs["meta"]["step"])
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["wrote_data"])
            candidate = ImportCandidate.objects.get(pk=result["candidate_id"])
            self.assertEqual(candidate.state, "blocked")
            self.assertNotIn("property_file", candidate.request)
            self.assertEqual(PropertyRecord.objects.get().address, "Old address")

    def test_a_second_building_file_adds_the_homes_that_the_first_one_lacks(self):
        publish_baseline(("P100", "P200"))
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = replace(
                harris_request(root), plan=HarrisImportPlan.from_legacy_scope("building-only")
            )
            buildings = extracted(root, HcadSourceId.REAL_BUILDING_LAND)
            with (buildings / "fixtures.txt").open("a") as rooms:
                rooms.write("P200\t1\tRMB\t3\nP200\t1\tRMF\t2\n")
            (buildings / "sub").mkdir()
            (buildings / "sub" / "building_res.txt").write_text(
                "acct\tbld_num\theat_ar\nP100\t1\t1800\nP200\t1\t1950\n"
            )

            result = run_harris_import(request)

            self.assertEqual((result.status, result.errors), (HarrisImportStatus.COMPLETED, ()))
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            self.assertEqual(candidate.state, "published")
            self.assertEqual(
                list(
                    BuildingDetail.objects.order_by("account_number").values_list(
                        "account_number", "heat_area"
                    )
                ),
                [("P100", 1800), ("P200", 1950)],
            )

    def test_a_second_property_file_leaves_the_property_only_candidate_blocked(self):
        self.baseline()
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = replace(
                harris_request(root), plan=HarrisImportPlan.from_legacy_scope("property-only")
            )
            owners = extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER)
            (owners / "sub").mkdir()
            (owners / "sub" / "real_acct.txt").write_text(
                "acct\tstate_class\ttot_appr_val\nP100\tA1\t250000\nP200\tA1\t260000\n"
            )

            result = run_harris_import(request)

            self.assertEqual((result.status, result.errors), (HarrisImportStatus.BLOCKED, ()))
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            self.assertEqual(candidate.state, "blocked")
            self.assertEqual(candidate.evidence["population"]["properties"], 2)
            self.assertEqual(PropertyRecord.objects.get().address, "Old address")

    def test_shared_request_keeps_old_property_and_building_during_publication(self):
        self.baseline()
        BuildingDetail.objects.update(bedrooms=5, heat_area=2500)
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root, prepare=True)
            prepared = run_harris_import(request)
            selected, resume = threading.Event(), threading.Event()
            observations, errors = [], []

            def reader():
                close_old_connections()

                def pause(execute, sql, params, many, context):
                    result = execute(sql, params, many, context)
                    if (
                        sql.startswith("SELECT")
                        and 'FROM "data_propertyrecord"' in sql
                        and not selected.is_set()
                    ):
                        selected.set()
                        if not resume.wait(20):
                            raise TimeoutError("Publication never resumed the reader")
                    return result

                try:
                    with connection.execute_wrapper(pause):
                        response = Client().get(reverse("similar_properties", args=["P100"]))
                        subject = response.context["subject"]
                        observations.append((subject.bedrooms, subject.living_area))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    connection.close()

            thread = threading.Thread(target=reader)
            thread.start()
            try:
                self.assertTrue(selected.wait(20))
                # Publication waits for the in-flight response, which finishes on the old data.
                threading.Timer(1, resume.set).start()
                started = time.monotonic()
                run_harris_import(
                    replace(request, load=HarrisApply(), candidate_id=prepared.candidate_id)
                )
                self.assertGreaterEqual(time.monotonic() - started, 1)
            finally:
                resume.set()
                thread.join(20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(observations, [(5, 2500.0)])
            response = self.client.get(reverse("similar_properties", args=["P100"]))
            self.assertEqual(response.context["subject"].bedrooms, 3)


class FullLoadStagingTests(TransactionTestCase):
    """A full load replaces every staged table, so it is not seeded with published rows."""

    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def load(self, request):
        with audited_operation("harris", "full", actor="operator") as operation:
            return operation, harris_candidate_load(request, operation)

    def test_only_a_full_load_replaces_published_rows(self):
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root, prepare=True)
            partial = replace(request, plan=HarrisImportPlan.from_legacy_scope("property-only"))
            self.assertTrue(self.load(request)[1].replaces_published)
            self.assertFalse(self.load(partial)[1].replaces_published)

    def test_a_full_load_prepares_the_same_content_as_a_seeded_one(self):
        publish_baseline()
        moment = datetime(2026, 10, 30, 12, tzinfo=UTC)
        prepared = []
        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(**_runtime_settings(root)),
            patch("counties.harris.etl_pipeline.persistence.timezone.now", return_value=moment),
            # Each persisted dataset otherwise records a random batch id.
            patch("counties.harris.etl_pipeline.persistence.uuid4", return_value=UUID(int=1)),
        ):
            request = harris_request(root, prepare=True)
            for replaces_published in (False, True):
                with audited_operation("harris", "full", actor="operator") as operation:
                    load = harris_candidate_load(request, operation)
                    candidate = prepare(
                        operation, replace(load, replaces_published=replaces_published)
                    ).candidate
                prepared.append((candidate.state, candidate.evidence["content_identity"]))
        self.assertEqual(prepared[0], prepared[1])
        # Pinned so a change to the bytes either mode identifies is caught (ADR-0024).
        self.assertEqual(
            prepared[0],
            (
                "prepared",
                {"sha256": "12dbf18d29c9a4cf025683c61771198065f4362ea4ef11211c11c8e93b36eae7"},
            ),
        )
        self.assertEqual(PropertyRecord.objects.get().address, "Old address")

    def staged_secondary_indexes_during(self, request):
        """The staged secondary indexes present as GIS, readiness and validation run."""
        from counties.harris.etl_pipeline import gis_loader, readiness

        seen = {}

        def observing(step, real):
            def observe(*args, **kwargs):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_schema()")
                    seen[step] = secondary_indexes(cursor.fetchone()[0])
                return real(*args, **kwargs) if real else None

            return observe

        with (
            patch.object(
                gis_loader, "load_gis_parcels", observing("gis", gis_loader.load_gis_parcels)
            ),
            patch.object(
                readiness,
                "refresh_property_readiness",
                observing("readiness", readiness.refresh_property_readiness),
            ),
            patch(
                "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
                observing("validation", lambda plan: CompletenessReport(lines=(), failures=())),
            ),
        ):
            result = run_harris_import(request)
        return result, seen

    def test_a_full_load_builds_secondary_indexes_after_readiness_and_publishes(self):
        publish_baseline()
        production = secondary_indexes("public")
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root)
            request = replace(request, load=HarrisApply(validate_completeness=True))
            result, seen = self.staged_secondary_indexes_during(request)
        self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
        self.assertEqual(ImportCandidate.objects.get(pk=result.candidate_id).state, "published")
        self.assertIn("data_property_owner_trgm_idx", production)
        self.assertEqual(seen, {"gis": [], "readiness": [], "validation": production})
        self.assertEqual(secondary_indexes("public"), production)

    def test_a_load_that_keeps_published_rows_keeps_its_secondary_indexes(self):
        publish_baseline()
        production = secondary_indexes("public")
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            request = harris_request(root)
            request = replace(
                request,
                plan=HarrisImportPlan.from_legacy_scope("property-and-building"),
                load=HarrisApply(validate_completeness=True),
            )
            result, seen = self.staged_secondary_indexes_during(request)
        # Without the parcels stage the home would lose its coordinates.
        self.assertEqual(result.status, HarrisImportStatus.AWAITING_REVIEW)
        self.assertEqual(seen, {"readiness": production, "validation": production})

    def test_a_building_only_refresh_leaves_a_still_ready_property_unwritten(self):
        from counties.harris.etl_pipeline import readiness

        publish_baseline()
        real_refresh = readiness.refresh_property_readiness
        versions = []

        def staged_row():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT current_schema(), ctid::text, is_data_ready FROM data_propertyrecord"
                )
                return cursor.fetchall()

        def observe():
            versions.append(staged_row())
            summary = real_refresh()
            versions.append(staged_row())
            return summary

        with (
            tempfile.TemporaryDirectory() as root,
            self.settings(**_runtime_settings(root)),
            patch.object(readiness, "refresh_property_readiness", observe),
        ):
            request = replace(
                harris_request(root), plan=HarrisImportPlan.from_legacy_scope("building-only")
            )
            result = run_harris_import(request)

        self.assertEqual(result.status, HarrisImportStatus.COMPLETED)
        before, after = versions
        self.assertEqual(before, after)
        ((schema, _, ready),) = after
        self.assertNotEqual(schema, "public")
        self.assertTrue(ready)
        self.assertTrue(PropertyRecord.objects.get().is_data_ready)
