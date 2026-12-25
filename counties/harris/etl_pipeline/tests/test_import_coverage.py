"""Identity-based coverage is measured through real Harris candidates."""

import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse

from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption, TaxUnitRate
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisExtractionMode,
    HarrisImportRequest,
    HarrisPrepare,
    run_harris_import,
)
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.source_catalog import HcadSourceId
from counties.harris.tasks_new import run_etl_pipeline


class HarrisCoverageTests(TransactionTestCase):
    def tearDown(self):
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')
        super().tearDown()

    def write_sources(self, root, identities, *, room_facts=True, value=""):
        """Write extracted files for ``identities``, each with ``value`` as its market value."""
        import geopandas as gpd
        from shapely.geometry import Point

        accounts, buildings, gis = (
            extracted(root, HcadSourceId.REAL_ACCOUNT_OWNER),
            extracted(root, HcadSourceId.REAL_BUILDING_LAND),
            extracted(root, HcadSourceId.GIS_PARCELS),
        )
        for directory in (accounts, buildings, gis):
            directory.mkdir(parents=True, exist_ok=True)
        (accounts / "real_acct.txt").write_text(
            "acct\tstate_class\ttot_appr_val\n"
            + "".join(f"{key}\tA1\t{value}\n" for key in identities)
        )
        (buildings / "building_res.txt").write_text(
            "acct\tbld_num\theat_ar\n" + "".join(f"{key}\t1\t1800\n" for key in identities)
        )
        (buildings / "fixtures.txt").write_text(
            "acct\tbld_num\ttype\tunits\n"
            + (
                "".join(f"{key}\t1\tRMB\t3\n{key}\t1\tRMF\t2\n" for key in identities)
                if room_facts
                else ""
            )
        )
        (buildings / "extra_features.txt").write_text(
            "acct\tbld_num\tcd\n" + "".join(f"{key}\t1\tGAR\n" for key in identities)
        )
        gpd.GeoDataFrame(
            {"ACCT": identities},
            geometry=[Point(3100000 + i, 13800000) for i in range(len(identities))],
            crs="EPSG:2278",
        ).to_file(gis / "parcels.shp")

    def prepare(self, root, identities, *, room_facts=True, prices=False, plan="full"):
        self.write_sources(
            root, identities, room_facts=room_facts, value="250000" if prices else ""
        )
        return run_harris_import(
            HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope(plan),
                data_year=2026,
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisPrepare(validate_completeness=False),
            )
        )

    def baseline(self, count=100):
        for number in range(count):
            key = f"P{number:03d}"
            prop = PropertyRecord.objects.create(
                account_number=key,
                address=key,
                is_residential=True,
                is_data_ready=True,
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

    def run_task(self, scope, *, data_year=2026):
        """Run the Celery task over the extracted files and return its operation."""
        with patch.object(run_etl_pipeline, "update_state"):
            run_etl_pipeline.run(
                skip_download=True,
                skip_extract=True,
                data_year=data_year,
                scope=scope,
                validate_contract=False,
            )
        operation = ImportOperation.objects.first()
        self.assertEqual(operation.errors, [])
        return operation

    def review_reasons(self, operation):
        return operation.candidate.evidence["coverage"]["review_reasons"]

    def publish_ready_for_tax(self, root, count):
        """Publish ``count`` homes of 2026 that are ready for every outcome, and return them."""
        self.baseline(count)
        PropertyRecord.objects.update(value=250000)
        identities = [f"P{number:03d}" for number in range(count)]
        self.write_sources(root, identities, value="250000")
        self.assertEqual(self.run_task("full").status, "published")
        TaxUnitRate.objects.create(
            county="harris", tax_year=2026, tax_unit_code="C", adopted_rate="0.01"
        )
        for key in identities:
            PropertyJurisdictionExemption.objects.create(
                county="harris",
                tax_year=2026,
                account_number=key,
                tax_unit_code="C",
                taxable_value=250000,
            )
        return identities

    def ready(self, operation, count):
        """The coverage evidence's ``count`` of each outcome."""
        outcomes = operation.candidate.evidence["coverage"]["outcomes"]
        return {name: outcome[count] for name, outcome in outcomes.items()}

    def test_exact_one_percent_is_allowed_and_growth_cannot_mask_two_percent_loss(self):
        self.baseline()
        for missing in (1, 2):
            with (
                self.subTest(missing=missing),
                tempfile.TemporaryDirectory() as root,
                self.settings(**_runtime_settings(root)),
            ):
                identities = [f"P{number:03d}" for number in range(missing, 100)] + [
                    f"NEW{number}" for number in range(100)
                ]
                result = self.prepare(root, identities)
                candidate = ImportCandidate.objects.get(pk=result.candidate_id)
                coverage = candidate.evidence["coverage"]
                search = coverage["outcomes"]["search"]
                self.assertEqual(search["prior_ready"], 100)
                self.assertEqual(search["unexplained_loss"], missing)
                self.assertEqual(search["retained_ready"], 100 - missing)
                self.assertEqual(search["additions"], 100)
                self.assertEqual(search["verified_removals"], [])
                self.assertEqual(coverage["requires_review"], missing == 2)
                self.assertEqual(PropertyRecord.objects.count(), 100)

    def test_ineligible_neighbors_cannot_qualify_an_equity_report(self):
        self.baseline(4)
        PropertyRecord.objects.update(value=250000)
        PropertyRecord.objects.exclude(account_number="P000").update(
            is_residential=False, is_data_ready=False
        )
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            result = self.prepare(root, [f"P{number:03d}" for number in range(4)], plan="gis-only")
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            report = candidate.evidence["coverage"]["outcomes"]["report"]
            self.assertEqual(report["total_ready"], 0)
            self.assertFalse(report["supported"])
            self.assertEqual(
                report["unavailable_reason"],
                "A qualifying equity comparison population is unavailable",
            )
            self.assertIn("three qualifying", str(report["exclusion_reasons"]))

    def test_unavailable_new_year_tax_inputs_do_not_block_property_coverage(self):
        self.baseline(4)
        PropertyRecord.objects.update(value=250000)
        ImportCandidate.objects.create(
            county="harris",
            operation=ImportOperation.objects.create(
                county="harris",
                intent="full",
                status="published",
                requested_year=2025,
                publication_after={"property_source_year": 2025},
            ),
            state="published",
            storage_schema=f"harris_candidate_{uuid4().hex}",
            evidence={"property_source_year": 2025},
            property_source_year=2025,
        )
        TaxUnitRate.objects.create(
            county="harris", tax_year=2025, tax_unit_code="C", adopted_rate="0.01"
        )
        for number in range(4):
            PropertyJurisdictionExemption.objects.create(
                county="harris",
                tax_year=2025,
                account_number=f"P{number:03d}",
                tax_unit_code="C",
                taxable_value=250000,
            )
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            result = self.prepare(root, [f"P{number:03d}" for number in range(4)], prices=True)
            candidate = ImportCandidate.objects.get(pk=result.candidate_id)
            coverage = candidate.evidence["coverage"]
            self.assertEqual(coverage["outcomes"]["tax"]["prior_ready"], 4)
            self.assertFalse(coverage["outcomes"]["tax"]["supported"])
            self.assertEqual(coverage["outcomes"]["tax"]["total_ready"], 0)
            self.assertTrue(coverage["automatic_publication_allowed"])
            self.assertEqual(
                PropertyJurisdictionExemption.objects.filter(county="harris").count(), 4
            )

    def test_a_new_year_is_published_before_its_tax_rates_are_loaded(self):
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            self.publish_ready_for_tax(root, 4)

            operation = self.run_task("full", data_year=2027)

            self.assertEqual((operation.status, published_year()), ("published", 2027))
            self.assertEqual(self.ready(operation, "prior_ready")["tax"], 4)
            self.assertEqual(self.ready(operation, "total_ready")["tax"], 0)

    def test_losing_every_coordinate_is_held_for_review(self):
        self.baseline(4)
        PropertyRecord.objects.update(value=250000)
        homes = list(PropertyRecord.objects.order_by("id").values())
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            self.write_sources(root, [home["account_number"] for home in homes], value="250000")

            operation = self.run_task("property-and-building")

            self.assertEqual(operation.status, "awaiting_review")
            self.assertEqual(
                self.review_reasons(operation),
                [
                    "comparable: unexplained loss exceeds 1%",
                    "report: unexplained loss exceeds 1%",
                ],
            )
            self.assertEqual(list(PropertyRecord.objects.order_by("id").values()), homes)

    def test_the_review_page_shows_why_the_lost_outcomes_are_unavailable(self):
        self.baseline(4)
        PropertyRecord.objects.update(value=250000)
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            self.write_sources(root, [f"P{number:03d}" for number in range(4)], value="250000")
            candidate = self.run_task("property-and-building").candidate
            self.client.force_login(get_user_model().objects.create_superuser("reviewer"))

            page = self.client.get(
                reverse("admin:data_importcandidate_review", args=[candidate.pk])
            )

        for text in (
            "<li>comparable: unexplained loss exceeds 1%</li>",
            "<li>report: unexplained loss exceeds 1%</li>",
            "<th>comparable (not supported: GIS coordinates unavailable)</th>",
        ):
            with self.subTest(text):
                self.assertContains(page, text, html=True)

    def test_losing_every_value_is_held_for_the_reports_alone(self):
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            identities = self.publish_ready_for_tax(root, 4)
            for value in ("", "0"):
                with self.subTest(value=value):
                    self.write_sources(root, identities, value=value)

                    operation = self.run_task("full")

                    self.assertEqual(operation.status, "awaiting_review")
                    self.assertEqual(
                        self.ready(operation, "prior_ready"),
                        {"search": 4, "comparable": 4, "report": 4, "tax": 4},
                    )
                    self.assertEqual(
                        self.ready(operation, "total_ready"),
                        {"search": 4, "comparable": 4, "report": 0, "tax": 0},
                    )
                    self.assertEqual(
                        self.review_reasons(operation), ["report: unexplained loss exceeds 1%"]
                    )
                    self.assertEqual(
                        set(PropertyRecord.objects.values_list("value", flat=True)), {250000}
                    )

    def test_losing_tax_totals_is_held_while_other_homes_keep_theirs(self):
        with tempfile.TemporaryDirectory() as root, self.settings(**_runtime_settings(root)):
            identities = self.publish_ready_for_tax(root, 6)
            self.write_sources(root, identities[2:], value="250000")

            operation = self.run_task("full")

            self.assertEqual(operation.status, "awaiting_review")
            self.assertEqual(self.ready(operation, "total_ready")["tax"], 4)
            self.assertIn("tax: unexplained loss exceeds 1%", self.review_reasons(operation))
