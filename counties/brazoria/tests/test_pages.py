from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from counties.brazoria.adapter import adapter
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
    SnapshotOutcome,
)
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)

SUBJECT = "000000010013"
SUBJECT_LATITUDE = Decimal("29.1700000")
#: The homes of ``seed_report_ready`` that can be compared with the subject, nearest first.
GOOD_HOMES = ["000000020001", "000000020002", "000000020003"]
#: Homes like the subject that are no comparables of it: one is 30 miles away, one has no place.
FAR_HOME, UNPLACED_HOME = "000000030001", "000000030002"
_LONGITUDE = Decimal("-95.4300000")
#: Where each home of ``seed_neighbourhood`` is, as latitude and longitude. All lie in the county.
NEIGHBOURHOOD: dict[str, tuple[Decimal, Decimal] | None] = {
    SUBJECT: (SUBJECT_LATITUDE, _LONGITUDE),
    **{
        prop_id: (SUBJECT_LATITUDE + Decimal(index) / Decimal("10000"), _LONGITUDE)
        for index, prop_id in enumerate(GOOD_HOMES, start=1)
    },
    FAR_HOME: (Decimal("29.6000000"), _LONGITUDE),
    UNPLACED_HOME: None,
}


def seed_report_ready(county_subject: str = SUBJECT) -> None:
    BrazoriaPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
    )
    seed_home(
        county_subject,
        owner_name="TARGET OWNER",
        situs_address="100 MAIN ST",
        assessed_value=Decimal("300000"),
        total_value=Decimal("300000"),
    )
    for index, prop_id in enumerate(GOOD_HOMES, start=1):
        seed_home(
            prop_id,
            owner_name=f"COMP {index}",
            situs_address=f"{100 + index} MAIN ST",
            latitude=NEIGHBOURHOOD[prop_id][0],
        )


def seed_neighbourhood() -> None:
    """The homes of ``NEIGHBOURHOOD``, for an instance of the ``verify`` skill."""
    seed_report_ready()
    far = NEIGHBOURHOOD[FAR_HOME]
    assert far is not None
    seed_home(
        FAR_HOME,
        owner_name="COMP FAR",
        situs_address="200 MAIN ST",
        latitude=far[0],
        longitude=far[1],
    )
    seed_home(
        UNPLACED_HOME,
        owner_name="COMP UNPLACED",
        situs_address="201 MAIN ST",
        latitude=None,
        longitude=None,
        coordinate_source="",
        coordinate_source_year=None,
    )


def seed_home(prop_id: str, *, acreage: str | None = "0.2500", **overrides: Any) -> None:
    """One home at the subject's place and like it in every scored fact, unless overridden."""
    fields = {
        "owner_name": "OWNER",
        "situs_address": "1 MAIN ST",
        "situs_city": "ANGLETON",
        "situs_zip": "77515",
        "latitude": SUBJECT_LATITUDE,
        "longitude": _LONGITUDE,
        "coordinate_source": "brazoria-cad-parcel",
        "coordinate_source_year": 2025,
        "living_area": Decimal("2000"),
        "year_built": 1980,
        "class_code": "4",
        "assessed_value": Decimal("250000"),
        "total_value": Decimal("250000"),
        "land_value": Decimal("50000"),
        "improvement_value": Decimal("250000"),
    }
    PropertyAccount.objects.create(prop_id=prop_id, tax_year=2025, **{**fields, **overrides})
    if acreage is not None:
        PropertyLand.objects.create(
            prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal(acreage)
        )
    PropertyImprovement.objects.create(
        prop_id=prop_id,
        tax_year=2025,
        imp_id="000000000001",
        improvement_type="R",
        year_built=1980,
    )
    PropertyBuildingCharacteristic.objects.create(
        prop_id=prop_id,
        tax_year=2025,
        imp_id="000000000001",
        bedrooms=3,
        bathrooms=Decimal("2"),
    )
    PropertyImprovementDetail.objects.create(
        prop_id=prop_id,
        tax_year=2025,
        imp_id="000000000001",
        detail_seq=1,
        detail_description="MAIN AREA",
    )
    PropertyExtraFeature.objects.create(
        prop_id=prop_id,
        tax_year=2025,
        imp_id="000000000001",
        detail_seq=1,
        feature_type="Fireplace",
        feature_value="10",
    )


def seed_tax_and_history(county_subject: str = SUBJECT) -> None:
    TaxUnitRate.objects.create(
        county="brazoria",
        tax_year=2025,
        tax_unit_code="GBC",
        tax_unit_name="Brazoria County",
        adopted_rate=Decimal("0.00260463"),
    )
    for code, name in (("CAD", "Brazoria Central Appraisal District"), ("GBC", "Brazoria County")):
        PropertyJurisdictionExemption.objects.create(
            county="brazoria",
            account_number=county_subject,
            tax_year=2025,
            tax_unit_code=code,
            tax_unit_name=name,
            exemption_code="",
            taxable_value=Decimal("300000"),
            assessed_value=Decimal("300000"),
        )
    AssessmentHistory.objects.create(
        county="brazoria",
        account_number=county_subject,
        tax_year=2025,
        assessed_value=Decimal("300000"),
        appraised_value=Decimal("300000"),
        market_value=Decimal("300000"),
    )


class BrazoriaSharedPagesTests(TestCase):
    def setUp(self):
        seed_report_ready()
        seed_tax_and_history()

    def test_comparables_page_and_report_are_ready_with_tax_and_history(self):
        response = self.client.get(
            reverse("brazoria_similar_properties", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "100 MAIN ST")
        self.assertContains(response, "Property ID")
        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Brazoria County Property Tax Protest Analysis")
        self.assertContains(response, "Complete")
        self.assertNotContains(response, "missing")

    def test_the_capped_value_is_the_assessed_value(self):
        """BCAD's appraised value is before any cap, so it must not be shown as the capped one."""
        AssessmentHistory.objects.filter(county="brazoria", account_number=SUBJECT).update(
            appraised_value=Decimal("340000"), market_value=Decimal("350000")
        )

        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )

        self.assertEqual(response.status_code, 200)
        report_year = response.context["assessment_history"][0]
        self.assertEqual(report_year["tax_year"], 2025)
        self.assertEqual(report_year["capped_value"], Decimal("300000"))
        self.assertNotContains(response, "340,000")

    def test_an_assessed_value_stands_in_for_a_missing_unit_base(self):
        """It is the value that owners are taxed on, unlike a county's market value."""
        PropertyJurisdictionExemption.objects.filter(
            county="brazoria", account_number=SUBJECT
        ).update(taxable_value=None)
        capabilities = adapter.capabilities(SUBJECT)
        self.assertTrue(capabilities.tax_impact_ready)

        impact = adapter.tax_impact(adapter.get_subject(SUBJECT), capabilities, Decimal("250000"))

        self.assertTrue(impact.may_show_totals)
        self.assertEqual(impact.estimated_savings, Decimal("130.23"))

    def test_subject_lookup_does_not_judge_readiness(self):
        """Of what a subject lookup could read, only readiness needs the home's land."""
        self.assertTrue(adapter.capabilities(SUBJECT).report_ready)

        with CaptureQueriesContext(connection) as queries:
            found = adapter.get_subject(SUBJECT)

        self.assertEqual(found.key, SUBJECT)
        table = PropertyLand._meta.db_table
        self.assertEqual([query["sql"] for query in queries if table in query["sql"]], [])

    def test_no_subject_for_an_unknown_id_or_without_an_active_snapshot(self):
        self.assertIsNone(adapter.get_subject("000000099999"))
        BrazoriaPropertySnapshot.objects.update(is_active=False)
        self.assertIsNone(adapter.get_subject(SUBJECT))
        response = self.client.get(reverse("brazoria_protest_analysis", args=[SUBJECT]))
        self.assertEqual(response.status_code, 404)

    def test_csv_and_pdf_exports_work(self):
        response = self.client.get(
            reverse("brazoria_protest_analysis_export", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("similarity_score", response.content.decode().splitlines()[0])
        response = self.client.get(
            reverse("brazoria_protest_analysis_pdf", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        body = response.content.decode("latin-1", errors="ignore")
        self.assertIn("Brazoria County Property Tax Protest Evidence Report", body)

    def test_search_and_export_show_only_brazoria_rows(self):
        response = self.client.get(reverse("brazoria_index"), {"owner_name": "TARGET"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, SUBJECT)
        self.assertContains(response, "Brazoria County")
        self.assertContains(response, "Partial data")

    def test_missing_adopted_rate_names_the_taxing_unit(self):
        TaxUnitRate.objects.filter(county="brazoria", tax_unit_code="GBC").delete()
        response = self.client.get(
            reverse("brazoria_protest_analysis", args=[SUBJECT]), {"min_score": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Adopted 2025 rate unavailable for taxing unit GBC (Brazoria County)"
        )
        self.assertContains(response, "Missing")

    def test_partial_unit_taxes_only_its_share(self):
        import tempfile
        from pathlib import Path

        from counties.brazoria.cad_refresh import CadRefreshStage
        from counties.brazoria.tests.helpers import entity_info_line
        from counties.common.tax_impact import calculate_tax_impact

        PropertyAccount.objects.filter(prop_id=SUBJECT, tax_year=2025).update(
            assessed_value=Decimal("300000")
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "APPRAISAL_ENTITY_INFO.TXT"
            path.write_text(
                "\r\n".join(
                    [
                        entity_info_line(SUBJECT, 2025, entity_code="CAD", assessed=280000),
                        entity_info_line(SUBJECT, 2025, entity_code="GBC", assessed=280000),
                        entity_info_line(
                            SUBJECT,
                            2025,
                            entity_id="000000000099",
                            entity_code="U1",
                            assessed=100000,
                            taxable=100000,
                        ),
                    ]
                )
                + "\r\n",
                encoding="utf-8",
            )
            CadRefreshStage()._load_entity_info(path, 2025)
        account = PropertyAccount.objects.get(prop_id=SUBJECT, tax_year=2025)
        self.assertEqual(account.assessed_value, Decimal("280000"))
        base = PropertyJurisdictionExemption.objects.get(
            county="brazoria", account_number=SUBJECT, tax_unit_code="U1", exemption_code=""
        )
        self.assertEqual(base.taxable_value, Decimal("100000"))
        self.assertEqual(base.assessed_value, Decimal("280000"))
        TaxUnitRate.objects.create(
            county="brazoria", tax_year=2025, tax_unit_code="U1", adopted_rate=Decimal("0.01")
        )
        result = calculate_tax_impact(
            SUBJECT, 2025, Decimal("250000"), county="brazoria", non_levying={"CAD": "district"}
        )
        unit = next(row for row in result.per_unit_breakdown if row["tax_unit_code"] == "U1")
        self.assertEqual(unit["current_taxable_value"], Decimal("100000.00"))
        self.assertEqual(unit["median_taxable_value"], Decimal("89285.71"))


class HomesThatCannotBeComparedTests(TestCase):
    """They take no place among the comparables, however well they match (issue #601)."""

    def setUp(self):
        seed_report_ready()

    def seed_ineligible(self, count: int, *, acreage: str | None) -> None:
        """Homes nearer than the good ones, and alike in all but the missing living area.

        With land they are in the land comparison mode, without it they cannot be compared at all.
        """
        for number in range(count):
            seed_home(f"0000000300{number:02d}", living_area=None, acreage=acreage)

    def found(self, max_results: int) -> list[str]:
        comps = adapter.find_comps(
            SUBJECT, max_distance_miles=10.0, max_results=max_results, min_score=30.0
        )
        return [comp.key for comp in comps]

    def test_the_page_and_the_report_show_the_homes_behind_them(self):
        self.seed_ineligible(50, acreage=None)

        for name in ("brazoria_similar_properties", "brazoria_protest_analysis"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, args=[SUBJECT]))

                self.assertEqual(response.status_code, 200)
                self.assertEqual({comp.key for comp in response.context["comps"]}, set(GOOD_HOMES))
                self.assertNotContains(response, "Comparable shortfall")
                self.assertNotContains(response, "closest matches")

    def test_the_best_homes_fill_the_result_limit(self):
        self.seed_ineligible(3, acreage=None)

        self.assertEqual(self.found(max_results=2), GOOD_HOMES[:2])
        self.assertEqual(self.found(max_results=50), GOOD_HOMES)

    def test_homes_of_the_other_comparison_mode_take_no_place_either(self):
        self.seed_ineligible(3, acreage="0.2500")

        self.assertEqual(self.found(max_results=2), GOOD_HOMES[:2])
        self.assertEqual(self.found(max_results=50), GOOD_HOMES)

    def assert_same_queries_for_1_and_30(self, *, comparable: bool) -> None:
        """The homes have no value: three with one make the subject's report ready, which costs
        two more queries that have nothing to do with the search."""
        PropertyAccount.objects.filter(prop_id__in=GOOD_HOMES).delete()
        counts = []
        for start, end in ((0, 1), (1, 30)):
            for number in range(start, end):
                seed_home(
                    f"0000000400{number:02d}",
                    living_area=Decimal("2000") if comparable else None,
                    acreage=None,
                    assessed_value=None,
                )
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(reverse("brazoria_similar_properties", args=[SUBJECT]))
            self.assertEqual(bool(page.context["comps"]), comparable)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_the_queries_of_the_page_do_not_grow_with_the_candidates(self):
        self.assert_same_queries_for_1_and_30(comparable=True)

    def test_the_queries_do_not_grow_when_no_candidate_can_be_compared(self):
        self.assert_same_queries_for_1_and_30(comparable=False)


class SearchReadinessReasonTests(TestCase):
    def test_an_account_without_an_owner_and_address_keeps_its_reason(self):
        BrazoriaPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.COMPLETED, cad_source_year=2025
        )
        seed_home(SUBJECT, owner_name="", situs_address="")

        self.assertEqual(
            adapter.capabilities(SUBJECT).reason_for("search"),
            "The active property record has no owner or address.",
        )


class SearchSortTests(TestCase):
    """Properties without land rows have no land value and no acreage, and come last (#615)."""

    #: Land value and acreage of each property that has land, in no order.
    LAND = {
        "000000000005": ("20000", "0.2"),
        "000000000002": ("0", "0"),
        "000000000006": ("90000", "0.9"),
        "000000000004": ("20000", "0.2"),
    }
    WITHOUT_LAND = ["000000000001", "000000000003", "000000000007"]

    def setUp(self):
        BrazoriaPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.COMPLETED, cad_source_year=2025
        )
        for prop_id in (*self.WITHOUT_LAND, *self.LAND):
            seed_home(prop_id, acreage=None)
        for prop_id, (value, acreage) in self.LAND.items():
            PropertyLand.objects.create(
                prop_id=prop_id,
                tax_year=2025,
                land_seq=1,
                land_value=Decimal(value),
                acreage=Decimal(acreage),
            )

    def orders(self, **params: str) -> list[list[str]]:
        """The property ids of the search page and of its CSV, in their order."""
        page = self.client.get(reverse("brazoria_index"), {"owner_name": "OWNER", **params})
        rows = self.client.get(
            reverse("brazoria_export_csv"), {"owner_name": "OWNER", **params}
        ).content.decode()
        ids = [*self.WITHOUT_LAND, *self.LAND]
        return [sorted(ids, key=text.index) for text in (page.content.decode(), rows)]

    def test_properties_without_a_sum_come_last_in_both_directions(self):
        down = ["000000000006", "000000000004", "000000000005", "000000000002"]
        up = ["000000000002", "000000000004", "000000000005", "000000000006"]
        for sort in ("land_value", "acreage"):
            for direction, order in (("desc", down), ("asc", up)):
                with self.subTest(sort, direction=direction):
                    expected = [*order, *self.WITHOUT_LAND]
                    self.assertEqual(self.orders(sort=sort, dir=direction), [expected] * 2)

    def test_the_other_columns_keep_the_order_that_their_index_has(self):
        for sort in ("owner_name", "situs_city", "situs_zip", "prop_id"):
            with self.subTest(sort):
                sql = str(adapter.search_queryset({"sort": sort, "dir": "desc"}).query)
                self.assertNotIn("NULLS", sql)

    def test_the_example_zip_code_lies_in_the_county(self):
        for name, zip_code in (("brazoria_index", "77515"), ("brazos_index", "77801")):
            with self.subTest(name):
                page = self.client.get(reverse(name))
                self.assertContains(page, f'placeholder="{zip_code}"')
