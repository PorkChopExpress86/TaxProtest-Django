"""Contract tests for the Brazos active-snapshot/readiness read module."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazos.adapter import adapter
from counties.brazos.models import (
    BrazosHistoricalCoverage,
    BrazosPropertySnapshot,
    HistoricalCoverageStatus,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyLand,
    SnapshotOutcome,
)
from counties.brazos.readiness import (
    BrazosActiveSnapshotReadiness,
    BrazosReadinessProjection,
    BrazosSnapshotFacts,
    readiness,
)
from counties.common.tax_impact import unavailable_tax_impact
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.common.tests.similarity_scenarios import build_brazos_residential_scenario

TARGET = "000000010013"

# The coverage reasons a user reads for an unavailable history year (#228).
NOT_RETRIEVED = "BCAD's certified records for this year could not be retrieved."
FAILED_CHECKS = "BCAD's records for this year did not pass data checks."
UNVERIFIED = "Records for this year could not be verified."


def tax_impact(key, median):
    """The tax impact a report asks for ``key``, at the given comparable median."""
    return adapter.tax_impact(adapter.get_subject(key), adapter.capabilities(key), median)


class ActiveSnapshotReadTests(TestCase):
    def test_projection_uses_the_published_snapshot_not_the_latest_account_row(self):
        prior = BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=2025,
            gis_source_year=2025,
            is_active=False,
        )
        active = BrazosPropertySnapshot.objects.create(
            tax_year=2024,
            outcome=SnapshotOutcome.PARTIAL,
            cad_source_year=2024,
        )
        PropertyAccount.objects.create(
            prop_id="000000010013", tax_year=prior.tax_year, owner_name="Newer row"
        )
        PropertyAccount.objects.create(
            prop_id="000000010013", tax_year=active.tax_year, owner_name="Published row"
        )

        projection = BrazosActiveSnapshotReadiness().project("000000010013")

        self.assertEqual(projection.tax_year, 2024)
        self.assertEqual(projection.owner_name, "Published row")
        self.assertTrue(projection.search_ready)

    def test_search_and_projection_share_trimmed_readiness_and_coordinate_provenance(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.PARTIAL,
            cad_source_year=2025,
        )
        PropertyAccount.objects.create(
            prop_id="whitespace-only",
            tax_year=2025,
            owner_name="  ",
            situs_address=" ",
            mailing_address=" ",
        )
        PropertyAccount.objects.create(
            prop_id="source-backed",
            tax_year=2025,
            owner_name="Owner",
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=2025,
        )

        readiness = BrazosActiveSnapshotReadiness()

        self.assertFalse(readiness.project_static("whitespace-only").search_ready)
        self.assertEqual(
            list(readiness.search_queryset().values_list("prop_id", flat=True)), ["source-backed"]
        )
        projection = readiness.project_static("source-backed")
        self.assertEqual(projection.coordinate_source, "bcad-certified-gis")
        self.assertEqual(projection.coordinate_source_year, 2025)

    def test_projection_uses_one_captured_active_snapshot(self):
        snapshot = BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.PARTIAL,
            cad_source_year=2025,
        )
        PropertyAccount.objects.create(
            prop_id="000000010013",
            tax_year=2025,
            owner_name="Owner",
        )
        table = BrazosPropertySnapshot._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            projection = BrazosActiveSnapshotReadiness().project("000000010013")

        snapshot_reads = [query for query in queries if table in query["sql"]]
        self.assertEqual(len(snapshot_reads), 1)
        self.assertEqual(projection.snapshot_id, snapshot.id)


class BrazosHistoryViewTests(TestCase):
    """The fixed five-year history view and its three year states (#227)."""

    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2025
        )

    def _history(self, year: int, assessed: str) -> None:
        AssessmentHistory.objects.create(
            account_number=TARGET, tax_year=year, county="brazos", assessed_value=Decimal(assessed)
        )

    def _coverage(self, year: int, status: str, category: str = "") -> None:
        BrazosHistoricalCoverage.objects.create(
            tax_year=year, status=status, failure_category=category
        )

    def _states(self) -> list[tuple[int, str, str, Decimal | None]]:
        return [
            (row["tax_year"], row["coverage_status"], row["coverage_reason"], row["assessed_value"])
            for row in BrazosActiveSnapshotReadiness().history_view(TARGET)
        ]

    def test_unavailable_coverage_outranks_rows_left_for_the_year(self):
        self._history(2025, "242613")
        self._coverage(2025, HistoricalCoverageStatus.UNAVAILABLE, "entity_info_year_mismatch")

        self.assertEqual(self._states()[0], (2025, "unavailable", FAILED_CHECKS, None))

    def test_each_year_is_available_unavailable_or_not_yet_assessed(self):
        self._history(2025, "242613")
        self._coverage(2025, HistoricalCoverageStatus.AVAILABLE)
        self._history(2024, "220000")  # rows from before coverage was recorded
        self._coverage(2023, HistoricalCoverageStatus.UNAVAILABLE, "source_unavailable")
        self._history(2020, "100000")  # outside the five-year window

        self.assertEqual(
            self._states(),
            [
                (2025, "available", "", Decimal("242613.00")),
                (2024, "available", "", Decimal("220000.00")),
                (2023, "unavailable", NOT_RETRIEVED, None),
                (2022, "not_yet_assessed", "", None),
                (2021, "not_yet_assessed", "", None),
            ],
        )

    def test_an_unavailable_year_shows_a_plain_language_reason_not_its_category(self):
        cases = {
            2025: ("source_listing_failed", NOT_RETRIEVED),
            2024: ("entity_info_missing", NOT_RETRIEVED),
            2023: ("entity_info_preflight_failed", FAILED_CHECKS),
            2022: ("a_category_from_an_older_import", UNVERIFIED),
            2021: ("", UNVERIFIED),
        }
        for year, (category, _reason) in cases.items():
            self._coverage(year, HistoricalCoverageStatus.UNAVAILABLE, category)

        self.assertEqual(
            [(year, reason) for year, _status, reason, _value in self._states()],
            [(year, reason) for year, (_category, reason) in cases.items()],
        )


class AdapterComparableReadingTests(TestCase):
    """Search rows, the subject and the comparables lookup read one active snapshot."""

    def snapshot_reads(self, call):
        table = BrazosPropertySnapshot._meta.db_table
        with CaptureQueriesContext(connection) as queries:
            result = call()
        return result, len([query for query in queries if table in query["sql"]])

    def test_subject_lookup_reads_the_active_snapshot_once(self):
        subject = build_brazos_residential_scenario()

        found, reads = self.snapshot_reads(lambda: adapter.get_subject(subject))

        self.assertEqual(found.key, subject)
        self.assertEqual(reads, 1)

    def test_subject_lookup_does_not_judge_readiness(self):
        """Of what a subject lookup could read, only readiness needs the home's land."""
        subject = build_brazos_residential_scenario()
        self.assertTrue(adapter.capabilities(subject).report_ready)

        with CaptureQueriesContext(connection) as queries:
            found = adapter.get_subject(subject)

        self.assertEqual(found.key, subject)
        table = PropertyLand._meta.db_table
        self.assertEqual([query["sql"] for query in queries if table in query["sql"]], [])

    def test_comparables_lookup_reads_one_snapshot_for_subject_and_peers(self):
        subject = build_brazos_residential_scenario()

        comps, reads = self.snapshot_reads(
            lambda: adapter.find_comps(
                subject, max_distance_miles=10.0, max_results=50, min_score=30.0
            )
        )

        self.assertTrue(comps)
        self.assertEqual(reads, 1)

    def test_search_rows_and_subject_lookup_never_run_a_comparables_search(self):
        subject = build_brazos_residential_scenario()
        forbidden = AssertionError("comparables search must not run")

        with (
            patch("counties.brazos.similarity.find_similar_properties", side_effect=forbidden),
            patch("counties.brazos.adapter.find_similar_properties", side_effect=forbidden),
        ):
            response = self.client.get(reverse("brazos_index"), {"owner_name": "OWNER"})
            found = adapter.get_subject(subject)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(row["protest_url"] for row in response.context["results"]))
        self.assertEqual(found.key, subject)


NO_FACTS = "The active property lacks enough comparable facts."
NO_COORDINATES = "Coordinates with source provenance are unavailable."
NO_OWNER = "The active property record has no owner or address."
REPORT = "At least three same-mode comparable-ready properties are required."
TAX = "Report-ready evidence and matching-year tax inputs are required."


class BrazosRecordFactsTests(TestCase):
    """Per-record readiness facts, pinned literally before they were gathered in bulk."""

    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2025
        )

    def account(self, prop_id, **overrides):
        fields = {
            "prop_id": prop_id,
            "tax_year": 2025,
            "owner_name": f"Owner {prop_id}",
            "latitude": Decimal("30.6700000"),
            "longitude": Decimal("-96.3700000"),
            "coordinate_source": "bcad-certified-gis",
            "coordinate_source_year": 2025,
            "living_area": Decimal("2000"),
            "class_code": "RV3",
            **overrides,
        }
        return PropertyAccount.objects.create(**fields)

    def improvement(self, prop_id, imp_id, *, kind="R", year_built=None, tax_year=2025):
        PropertyImprovement.objects.create(
            prop_id=prop_id,
            imp_id=imp_id,
            tax_year=tax_year,
            improvement_type=kind,
            year_built=year_built,
        )

    def building(self, prop_id, imp_id, *, bedrooms=None, bathrooms=None, tax_year=2025):
        PropertyBuildingCharacteristic.objects.create(
            prop_id=prop_id,
            imp_id=imp_id,
            tax_year=tax_year,
            bedrooms=bedrooms,
            bathrooms=bathrooms,
        )

    def build_matrix(self):
        """Each residential-area account has the class fact; one more fact decides its mode."""
        self.account("class-only")
        # "10" sorts before "9": the first residential improvement has no year built.
        self.account("first-imp-by-id")
        self.improvement("first-imp-by-id", "9", year_built=1990)
        self.building("first-imp-by-id", "9", bedrooms=3)
        self.improvement("first-imp-by-id", "10")
        # A non-residential improvement never supplies residential facts.
        self.account("non-residential-imp")
        self.improvement("non-residential-imp", "1", kind="C", year_built=2000)
        self.improvement("non-residential-imp", "5")
        # Two properties share one improvement id; only one has room facts.
        self.account("shared-imp-bare")
        self.improvement("shared-imp-bare", "77")
        self.building("shared-imp-bare", "77", bedrooms=4, tax_year=2024)
        self.account("shared-imp-rooms")
        self.improvement("shared-imp-rooms", "77")
        self.building("shared-imp-rooms", "77", bedrooms=3)
        self.account("null-rooms")
        self.improvement("null-rooms", "1")
        self.building("null-rooms", "1")
        self.account("baths-only")
        self.improvement("baths-only", "1")
        self.building("baths-only", "1", bathrooms=Decimal("2.00"))
        self.account("imp-year-built")
        self.improvement("imp-year-built", "1", year_built=1975)
        self.account("account-year-built", year_built=1980)
        # A zero year built is no year built.
        self.account("zero-year-built", year_built=0)
        # A whitespace-only class code is no class; the land alone makes it land mode.
        self.account("blank-class-land", class_code="\t")
        PropertyLand.objects.create(
            prop_id="blank-class-land", tax_year=2025, land_seq=1, acreage=Decimal("1.0000")
        )
        self.account("land-fact")
        PropertyLand.objects.create(
            prop_id="land-fact", tax_year=2025, land_seq=1, acreage=Decimal("0.2500")
        )
        PropertyLand.objects.create(
            prop_id="prior-year-land", tax_year=2024, land_seq=1, acreage=Decimal("1.0000")
        )
        self.account("prior-year-land")
        self.account("features")
        PropertyExtraFeature.objects.create(
            prop_id="features", imp_id="1", tax_year=2025, feature_type="POOL"
        )
        self.account("land-only", living_area=None, class_code="")
        PropertyLand.objects.create(
            prop_id="land-only", tax_year=2025, land_seq=1, acreage=Decimal("1.0000")
        )
        PropertyLand.objects.create(prop_id="land-only", tax_year=2025, land_seq=2, acreage=None)
        self.account("null-acreage", living_area=None)
        PropertyLand.objects.create(prop_id="null-acreage", tax_year=2025, land_seq=1, acreage=None)
        self.account("no-coordinates", latitude=None, year_built=1980)
        self.account("no-provenance", coordinate_source="", year_built=1980)
        self.account("blank-owner", owner_name="  ", year_built=1980)

    expected = {
        "class-only": (True, None, (NO_FACTS,)),
        "first-imp-by-id": (True, None, (NO_FACTS,)),
        "non-residential-imp": (True, None, (NO_FACTS,)),
        "shared-imp-bare": (True, None, (NO_FACTS,)),
        "shared-imp-rooms": (True, "residential", ()),
        "null-rooms": (True, None, (NO_FACTS,)),
        "baths-only": (True, "residential", ()),
        "imp-year-built": (True, "residential", ()),
        "account-year-built": (True, "residential", ()),
        "zero-year-built": (True, None, (NO_FACTS,)),
        "blank-class-land": (True, "land", ()),
        "land-fact": (True, "residential", ()),
        "prior-year-land": (True, None, (NO_FACTS,)),
        "features": (True, "residential", ()),
        "land-only": (True, "land", ()),
        "null-acreage": (True, None, (NO_FACTS,)),
        "no-coordinates": (True, None, (NO_COORDINATES,)),
        "no-provenance": (True, None, (NO_COORDINATES,)),
        "blank-owner": (False, "residential", ()),
    }

    def assert_matches_expected(self, projection):
        search_ready, mode, comparable_reason = self.expected[projection.prop_id]
        reasons = []
        if not search_ready:
            reasons.append(("search", NO_OWNER))
        reasons += [("comparable", reason) for reason in comparable_reason]
        reasons += [("report", REPORT), ("tax", TAX)]
        self.assertEqual(
            (
                projection.search_ready,
                projection.comparison_mode,
                projection.comparable_ready,
                projection.report_ready,
                projection.tax_impact_ready,
                projection.reasons,
            ),
            (search_ready, mode, mode is not None, False, False, tuple(reasons)),
            projection.prop_id,
        )

    def test_static_projection_judges_each_record_from_its_own_facts(self):
        self.build_matrix()
        readiness = BrazosActiveSnapshotReadiness()
        for prop_id in self.expected:
            self.assert_matches_expected(readiness.project_static(prop_id))

    def test_chunked_projections_equal_each_single_projection(self):
        self.build_matrix()
        readiness = BrazosActiveSnapshotReadiness()
        accounts = list(PropertyAccount.objects.order_by("prop_id"))
        singles = [readiness.project_static(account.prop_id) for account in accounts]

        for chunk_size in (1, 2, len(accounts)):
            with self.subTest(chunk_size=chunk_size):
                chunked = list(readiness.static_projections(accounts, chunk_size=chunk_size))
                self.assertEqual(chunked, singles)
        for projection in singles:
            self.assert_matches_expected(projection)

    def test_one_property_counts_its_mode_pool_as_the_survey_does(self):
        """Three plain peers per mode, so each matrix record alone decides if a pool is reached."""
        self.build_matrix()
        for index in range(3):
            self.account(f"peer-res-{index}", year_built=1980, assessed_value=Decimal("250000"))
            self.account(f"peer-land-{index}", class_code="", assessed_value=Decimal("250000"))
            PropertyLand.objects.create(
                prop_id=f"peer-land-{index}", tax_year=2025, land_seq=1, acreage=Decimal("1")
            )
        readiness = BrazosActiveSnapshotReadiness()
        no_living_area = {"land-only", "null-acreage"}

        matrix = PropertyAccount.objects.filter(prop_id__in=self.expected)
        for prop_id, (_, mode, _) in self.expected.items():
            with self.subTest(prop_id):
                matrix.update(assessed_value=None)
                matrix.filter(prop_id=prop_id).update(assessed_value=Decimal("250000"))
                survey = readiness.survey()

                self.assertEqual({key: readiness.project(key) for key in survey}, survey)
                self.assertEqual(
                    (survey["peer-res-0"].report_ready, survey["peer-land-0"].report_ready),
                    (mode == "residential", mode == "land" and prop_id not in no_living_area),
                )

    def test_a_chunk_costs_the_same_queries_for_one_record_or_many(self):
        self.build_matrix()
        bare = self.account("bare", class_code="")
        readiness = BrazosActiveSnapshotReadiness()
        snapshot = readiness.active_snapshot()
        accounts = list(PropertyAccount.objects.order_by("prop_id"))

        with CaptureQueriesContext(connection) as one:
            list(readiness.static_projections([bare], snapshot=snapshot))
        with CaptureQueriesContext(connection) as many:
            list(readiness.static_projections(accounts, snapshot=snapshot))

        self.assertGreater(len(one), 0)
        self.assertEqual(len(many), len(one))


NO_EQUITY = "Positive assessed value and living area are required for a report."
POOL_TOO_SMALL = (
    "At least three same-mode comparable-ready properties with equity facts are required."
)


def record(prop_id="subject", *, mode="residential", equity=True):
    """A per-record reading as the static projection yields it."""
    reasons = [] if mode else [("comparable", NO_FACTS)]
    return BrazosReadinessProjection(
        snapshot_id=1,
        tax_year=2025,
        prop_id=prop_id,
        owner_name="Owner",
        search_ready=True,
        comparable_ready=mode is not None,
        has_equity_facts=equity,
        report_ready=False,
        tax_impact_ready=False,
        comparison_mode=mode,
        coordinate_source="bcad-certified-gis",
        coordinate_source_year=2025,
        reasons=(*reasons, ("report", REPORT), ("tax", TAX)),
    )


class BrazosReadinessRuleTests(SimpleTestCase):
    """The one report rule: a dataset pool of same-mode equity peers, no distance or score."""

    def judge(self, subject, pool, tax_gap=None):
        """``pool`` counts the report-pool members of each mode, the subject's included."""
        members = [
            record(f"{mode}-{index}", mode=mode)
            for mode, count in pool.items()
            for index in range(count)
        ]
        facts = BrazosSnapshotFacts.surveyed(members)
        result = readiness(subject, facts, tax_gap=tax_gap)
        return result.report_ready, result.tax_impact_ready, dict(result.reasons)

    def test_three_other_same_mode_pool_members_make_the_subject_report_ready(self):
        self.assertEqual(self.judge(record(), {"residential": 4}), (True, True, {}))

    def test_two_other_pool_members_are_too_few(self):
        self.assertEqual(
            self.judge(record(), {"residential": 3}),
            (False, False, {"report": POOL_TOO_SMALL, "tax": POOL_TOO_SMALL}),
        )

    def test_only_same_mode_members_count(self):
        self.assertEqual(self.judge(record(), {"residential": 3, "land": 40})[0], False)
        self.assertEqual(self.judge(record(mode="land"), {"residential": 40, "land": 4})[0], True)

    def test_a_subject_without_equity_facts_is_not_report_ready(self):
        self.assertEqual(
            self.judge(record(equity=False), {"residential": 40}),
            (False, False, {"report": NO_EQUITY, "tax": NO_EQUITY}),
        )

    def test_a_subject_that_is_not_comparable_ready_keeps_its_comparable_reason(self):
        self.assertEqual(
            self.judge(record(mode=None), {"residential": 40}),
            (
                False,
                False,
                {"comparable": NO_FACTS, "report": NO_FACTS, "tax": NO_FACTS},
            ),
        )

    def test_a_report_ready_subject_is_tax_ready_only_without_a_tax_gap(self):
        gap = "Adopted 2025 rate unavailable for taxing unit G1"
        self.assertEqual(
            self.judge(record(), {"residential": 4}, tax_gap=gap),
            (True, False, {"tax": gap}),
        )


class BrazosReportPoolTests(TestCase):
    """Report-ready is a dataset pool: one property and the whole snapshot agree."""

    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.COMPLETED, cad_source_year=2025
        )
        self.reader = BrazosActiveSnapshotReadiness()

    def account(self, prop_id, *, latitude="30.6700000", land=None, **overrides):
        fields = {
            "prop_id": prop_id,
            "tax_year": 2025,
            "owner_name": f"Owner {prop_id}",
            "latitude": Decimal(latitude),
            "longitude": Decimal("-96.3700000"),
            "coordinate_source": "bcad-certified-gis",
            "coordinate_source_year": 2025,
            "living_area": Decimal("2000"),
            "assessed_value": Decimal("250000"),
            "class_code": "RV3",
            "year_built": 1980,
            **overrides,
        }
        account = PropertyAccount.objects.create(**fields)
        if land is not None:
            PropertyLand.objects.create(
                prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal(land)
            )
        return account

    def residential_pool(self, count, *, prefix="res"):
        # Each peer sits about 69 miles further north: far beyond any search radius.
        for index in range(count):
            self.account(f"{prefix}-{index}", latitude=f"{30 + index}.0000000")

    def test_distant_same_mode_peers_make_a_property_report_ready(self):
        self.residential_pool(4)

        projection = self.reader.project("res-0")

        self.assertTrue(projection.report_ready, projection.reason_for("report"))
        self.assertEqual(
            projection.reason_for("tax"),
            "No 2025 jurisdiction and exemption rows for this property",
        )

    def test_readiness_never_runs_a_comparables_search(self):
        self.residential_pool(4)
        forbidden = AssertionError("comparables search must not run")

        with (
            patch("counties.brazos.similarity.find_similar_properties", side_effect=forbidden),
            patch("counties.brazos.adapter.find_similar_properties", side_effect=forbidden),
        ):
            single = self.reader.project("res-0")
            survey = self.reader.survey()
            capabilities = adapter.capabilities("res-0")

        self.assertTrue(single.report_ready)
        self.assertTrue(survey["res-0"].report_ready)
        self.assertTrue(capabilities.report_ready)

    def test_the_answer_is_recomputed_on_every_read(self):
        self.residential_pool(3)
        self.assertFalse(adapter.capabilities("res-0").report_ready)

        self.residential_pool(1, prefix="late")

        self.assertTrue(adapter.capabilities("res-0").report_ready)

    def test_a_sparse_mode_pool_costs_the_same_queries_at_any_snapshot_size(self):
        for index in range(3):
            self.account(f"land-{index}", class_code="", year_built=None, land="1.0000")
        self.residential_pool(3)

        def project():
            with CaptureQueriesContext(connection) as queries:
                self.assertFalse(self.reader.project("land-0").report_ready)
            return len(queries)

        small = project()
        # Far more report-pool members of the other mode than one scan chunk holds.
        PropertyAccount.objects.bulk_create(
            PropertyAccount(
                prop_id=f"more-{index}",
                tax_year=2025,
                owner_name="Owner",
                latitude=Decimal("31.0000000"),
                longitude=Decimal("-96.3700000"),
                coordinate_source="bcad-certified-gis",
                coordinate_source_year=2025,
                living_area=Decimal("2000"),
                assessed_value=Decimal("250000"),
                class_code="RV3",
                year_built=1980,
            )
            for index in range(450)
        )

        self.assertEqual(project(), small)

    def build_mixed_snapshot(self):
        self.residential_pool(4)
        # Equity facts are required of the subject and of every pool member.
        self.account("no-assessed", assessed_value=None)
        self.account("zero-area", living_area=Decimal("0"), land="0.5000")
        self.account("no-coordinates", latitude="0", longitude=None)
        self.account("no-provenance", coordinate_source="")
        self.account("bare", class_code="", year_built=None)
        # Land-mode members never count toward the residential pool, and only
        # three land-mode members are too few for one another.
        for index in range(3):
            self.account(f"land-{index}", class_code="", year_built=None, land="1.0000")
        self.account("land-no-area", class_code="", year_built=None, living_area=None, land="2")
        PropertyJurisdictionExemption.objects.create(
            county="brazos",
            tax_year=2025,
            account_number="res-1",
            tax_unit_code="S1",
            tax_unit_name="BRYAN ISD",
            taxable_value=Decimal("250000"),
        )
        TaxUnitRate.objects.create(
            county="brazos", tax_year=2025, tax_unit_code="S1", adopted_rate=Decimal("0.011")
        )

    def test_one_property_and_the_snapshot_survey_agree_for_every_property(self):
        self.build_mixed_snapshot()
        singles = {
            prop_id: self.reader.project(prop_id)
            for prop_id in PropertyAccount.objects.values_list("prop_id", flat=True)
        }

        for chunk_size in (1, 3, len(singles)):
            with self.subTest(chunk_size=chunk_size):
                self.assertEqual(self.reader.survey(chunk_size=chunk_size), singles)
        self.assertEqual(
            {prop_id for prop_id, projection in singles.items() if projection.report_ready},
            {"res-0", "res-1", "res-2", "res-3"},
        )
        self.assertEqual(
            {prop_id for prop_id, projection in singles.items() if projection.tax_impact_ready},
            {"res-1"},
        )
        self.assertEqual(
            {prop_id: projection.reason_for("report") for prop_id, projection in singles.items()},
            {
                "res-0": None,
                "res-1": None,
                "res-2": None,
                "res-3": None,
                "no-assessed": NO_EQUITY,
                "zero-area": NO_EQUITY,
                "no-coordinates": NO_COORDINATES,
                "no-provenance": NO_COORDINATES,
                "bare": NO_FACTS,
                "land-0": POOL_TOO_SMALL,
                "land-1": POOL_TOO_SMALL,
                "land-2": POOL_TOO_SMALL,
                "land-no-area": NO_EQUITY,
            },
        )

    def test_a_fourth_land_member_completes_the_land_pool(self):
        self.build_mixed_snapshot()
        self.account("land-3", class_code="", year_built=None, land="1.0000")

        self.assertTrue(self.reader.project("land-0").report_ready)
        self.assertTrue(self.reader.survey()["land-3"].report_ready)
        self.assertFalse(self.reader.project("bare").report_ready)


class BrazosTaxReadinessTests(TestCase):
    """Tax readiness names the exact missing input, and units that levy nothing need no rate."""

    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=2025,
            gis_source_year=2025,
        )
        for index, prop_id in enumerate([TARGET, "000000020001", "000000020002", "000000020003"]):
            PropertyAccount.objects.create(
                prop_id=prop_id,
                tax_year=2025,
                owner_name=f"OWNER {index}",
                situs_address=f"{100 + index} MAIN ST",
                situs_zip="77801",
                latitude=Decimal("30.6700000") + Decimal(index) / Decimal("100000"),
                longitude=Decimal("-96.3700000"),
                coordinate_source="bcad-certified-gis",
                coordinate_source_year=2025,
                living_area=Decimal("2000"),
                assessed_value=Decimal("300000") if index == 0 else Decimal("250000"),
                class_code="RV3",
            )
            PropertyLand.objects.create(
                prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal("0.2500")
            )
        TaxUnitRate.objects.create(
            county="brazos", tax_year=2025, tax_unit_code="S1", adopted_rate=Decimal("0.011")
        )

    def unit(
        self,
        code,
        name,
        exemption_code="",
        amount=None,
        *,
        account=TARGET,
        percent=None,
        taxable=Decimal("300000"),
    ):
        PropertyJurisdictionExemption.objects.create(
            county="brazos",
            tax_year=2025,
            account_number=account,
            tax_unit_code=code,
            tax_unit_name=name,
            exemption_code=exemption_code,
            exemption_amount=amount,
            exemption_percent=percent,
            taxable_value=None if exemption_code else taxable,
        )

    def test_a_percent_exemption_is_verified(self):
        self.unit("S1", "BRYAN ISD")
        self.unit("S1", "BRYAN ISD", exemption_code="OV65", percent=Decimal("20"))
        projection = BrazosActiveSnapshotReadiness().project(TARGET)
        self.assertTrue(projection.tax_impact_ready, projection.reason_for("tax"))

    def test_a_missing_taxable_value_falls_back_to_a_matching_year_assessment(self):
        self.unit("S1", "BRYAN ISD", taxable=None)
        gap = "2025 taxable or assessed value unavailable"
        readiness = BrazosActiveSnapshotReadiness()
        self.assertEqual(readiness.project(TARGET).reason_for("tax"), gap)

        history = AssessmentHistory.objects.create(
            county="brazos", account_number=TARGET, tax_year=2025, assessed_value=None
        )
        self.assertEqual(readiness.project(TARGET).reason_for("tax"), gap)

        history.assessed_value = Decimal("300000")
        history.save()
        self.assertTrue(readiness.project(TARGET).tax_impact_ready)

        # BCAD's assessed value is after any cap, so it can stand in for the base.
        tax = tax_impact(TARGET, Decimal("250000"))
        self.assertEqual(tax.completeness, "complete")
        self.assertEqual(tax.current_tax_owed, Decimal("3300.00"))
        self.assertEqual(tax.median_tax_owed, Decimal("2750.00"))
        self.assertEqual(tax.estimated_savings, Decimal("550.00"))
        self.assertFalse(tax.warnings)

    def test_a_unit_is_named_from_its_base_row_whatever_the_row_order(self):
        self.unit("S1", "BRYAN ISD")
        self.unit("W9", "WATER DISTRICT NINE", exemption_code="HS", amount=Decimal("1000"))
        self.unit("W9", "WD 9")
        self.unit("Q7", "", exemption_code="HS", amount=Decimal("1000"))
        self.unit("Q7", "")
        self.unit("Q7", "QUAIL DISTRICT", exemption_code="OV65", amount=Decimal("1000"))

        self.assertEqual(
            BrazosActiveSnapshotReadiness().project(TARGET).reason_for("tax"),
            "Adopted 2025 rate unavailable for taxing units Q7 (QUAIL DISTRICT), W9 (WD 9)",
        )

    def test_tax_inputs_for_a_chunk_equal_each_single_property(self):
        neighbours = ["000000020001", "000000020002", "000000020003"]
        self.unit("S1", "BRYAN ISD")
        self.unit("S1", "BRYAN ISD", account=neighbours[0], taxable=None)
        self.unit("S1", "BRYAN ISD", account=neighbours[1])
        self.unit("Q7", "", account=neighbours[1])
        self.unit("S1", "BRYAN ISD", account=neighbours[2], exemption_code="HS")
        expected = {
            TARGET: None,
            neighbours[0]: "2025 taxable or assessed value unavailable",
            neighbours[1]: "Adopted 2025 rate unavailable for taxing unit Q7",
            neighbours[2]: (
                "2025 exemption amounts are unverified for taxing unit S1 (BRYAN ISD); "
                "2025 gross jurisdiction base unavailable for taxing unit S1 (BRYAN ISD)"
            ),
            "000000099999": "No 2025 jurisdiction and exemption rows for this property",
        }
        readiness = BrazosActiveSnapshotReadiness()

        for chunk_size in (1, 2, len(expected)):
            with self.subTest(chunk_size=chunk_size):
                self.assertEqual(
                    readiness.tax_input_gaps(expected, tax_year=2025, chunk_size=chunk_size),
                    expected,
                )
        for prop_id in [TARGET, *neighbours]:
            projection = readiness.project(prop_id)
            self.assertTrue(projection.report_ready, projection.reason_for("report"))
            self.assertEqual(projection.reason_for("tax"), expected[prop_id])

    def test_tax_inputs_cost_the_same_queries_for_one_property_or_many(self):
        prop_ids = [TARGET, "000000020001", "000000020002", "000000020003"]
        for prop_id in prop_ids:
            self.unit("S1", "BRYAN ISD", account=prop_id)
            self.unit("G1", "BRAZOS COUNTY", account=prop_id)
        readiness = BrazosActiveSnapshotReadiness()

        with CaptureQueriesContext(connection) as one:
            readiness.tax_input_gaps([TARGET], tax_year=2025)
        with CaptureQueriesContext(connection) as many:
            readiness.tax_input_gaps(prop_ids, tax_year=2025)

        self.assertGreater(len(one), 0)
        self.assertEqual(len(many), len(one))

    def test_units_that_levy_no_tax_need_no_rate(self):
        self.unit("S1", "BRYAN ISD")
        self.unit("CAD", "BRAZOS CENTRAL APPRAISAL DISTRICT")
        self.unit("ZRFND", "BCAD REFUND")
        self.unit("TZ21B", "BRYAN TAX INCREMENT ZONE #21")
        projection = BrazosActiveSnapshotReadiness().project(TARGET)
        self.assertTrue(projection.tax_impact_ready, projection.reason_for("tax"))
        tax = tax_impact(TARGET, Decimal("250000"))
        self.assertEqual(tax.completeness, "complete")
        self.assertEqual(tax.current_tax_owed, Decimal("3300.00"))
        warnings = {row["tax_unit_code"]: row["warning"] for row in tax.per_unit_breakdown}
        self.assertIn("levies no tax", warnings["TZ21B"])
        self.assertIn("levies no tax", warnings["CAD"])

    def test_a_property_without_matching_year_rows_says_which_year(self):
        self.assertEqual(
            BrazosActiveSnapshotReadiness().project(TARGET).reason_for("tax"),
            "No 2025 jurisdiction and exemption rows for this property",
        )

    def test_report_names_each_missing_tax_input(self):
        TaxUnitRate.objects.create(
            county="brazos", tax_year=2025, tax_unit_code="G1", adopted_rate=Decimal("0.004")
        )
        self.unit("S1", "BRYAN ISD")
        self.unit("S2", "COLLEGE STATION ISD")
        self.unit("G1", "BRAZOS COUNTY")
        self.unit("G1", "BRAZOS COUNTY", exemption_code="UNVERIFIED")
        self.unit("W9", "", exemption_code="HS", amount=Decimal("100000"))
        gaps = (
            "2025 exemption amounts are unverified for taxing unit G1 (BRAZOS COUNTY); "
            "2025 gross jurisdiction base unavailable for taxing unit W9; "
            "Adopted 2025 rate unavailable for taxing units S2 (COLLEGE STATION ISD), W9"
        )
        self.assertEqual(BrazosActiveSnapshotReadiness().project(TARGET).reason_for("tax"), gaps)
        response = self.client.get(reverse("brazos_protest_analysis", args=[TARGET]))
        self.assertEqual(response.context["tax_impact"].completeness, "missing")
        self.assertContains(response, "COLLEGE STATION ISD")
        self.assertEqual(response.context["tax_impact"].warnings, [gaps])

    def test_unavailable_tax_impact_has_the_shared_unavailable_shape(self):
        gap = "No 2025 jurisdiction and exemption rows for this property"
        self.assertEqual(
            tax_impact(TARGET, Decimal("250000")),
            unavailable_tax_impact(2025, gap),
        )

    def test_without_an_active_snapshot_there_is_no_report_to_price(self):
        BrazosPropertySnapshot.objects.update(is_active=False)
        self.assertIsNone(adapter.get_subject(TARGET))
        self.assertEqual(
            adapter.capabilities(TARGET).reason_for("tax"),
            "No active detailed Brazos property record is available for this property.",
        )
        response = self.client.get(reverse("brazos_protest_analysis", args=[TARGET]))
        self.assertEqual(response.status_code, 404)
