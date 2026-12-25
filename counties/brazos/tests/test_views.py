"""Tests for the Brazos County pages, rendered by the shared county web layer."""

from __future__ import annotations

import csv
import re
from decimal import Decimal
from io import StringIO

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape, strip_tags

from counties.brazos.models import (
    BrazosHistoricalCoverage,
    BrazosPropertySnapshot,
    HistoricalCoverageStatus,
    PropertyAccount,
    PropertyLand,
    SnapshotOutcome,
)
from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_shared_route_characterization import (
    page_history_rows,
    pdf_history_lines,
)


class BrazosIndexViewTests(TestCase):
    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.PARTIAL,
            cad_source_year=2025,
        )
        PropertyAccount.objects.create(
            prop_id="000000010002",
            tax_year=2025,
            owner_name="STASNY FAMILY RANCH LLC",
            situs_address="7932 DRUMMER CIR",
            situs_city="COLLEGE STATION",
            situs_state="TX",
            situs_zip="77845-8087",
        )
        PropertyAccount.objects.create(
            prop_id="000000010003",
            tax_year=2025,
            owner_name="SMITH JOHN",
            situs_address="512 HELENA ST",
            situs_city="BRYAN",
            situs_state="TX",
            situs_zip="77801",
        )
        PropertyLand.objects.create(
            prop_id="000000010002",
            tax_year=2025,
            land_seq=1,
            land_value=Decimal("2833677"),
            acreage=Decimal("573.9000"),
        )

    def test_no_filters_renders_empty_results(self):
        response = self.client.get(reverse("brazos_index"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["results"], [])
        self.assertFalse(response.context["filters_applied"])

    def test_owner_name_filter_returns_matching_account_with_land_totals(self):
        response = self.client.get(reverse("brazos_index"), {"owner_name": "STASNY"})
        self.assertEqual(response.status_code, 200)
        results = response.context["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["prop_id"], "000000010002")
        self.assertEqual(results[0]["land_value"], Decimal("2833677"))
        self.assertEqual(results[0]["acreage"], Decimal("573.9000"))
        self.assertContains(response, "STASNY FAMILY RANCH LLC")

    def test_owner_name_filter_excludes_non_matching_account(self):
        response = self.client.get(reverse("brazos_index"), {"owner_name": "STASNY"})
        self.assertNotContains(response, "SMITH JOHN")

    def test_address_filter(self):
        response = self.client.get(reverse("brazos_index"), {"address": "HELENA"})
        results = response.context["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["prop_id"], "000000010003")

    def test_zip_filter(self):
        response = self.client.get(reverse("brazos_index"), {"zip_code": "77801"})
        results = response.context["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["prop_id"], "000000010003")

    def test_account_with_no_land_rows_shows_none(self):
        response = self.client.get(reverse("brazos_index"), {"owner_name": "SMITH"})
        results = response.context["results"]
        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0]["land_value"])

    def test_account_without_coordinates_has_no_location(self):
        response = self.client.get(reverse("brazos_index"), {"owner_name": "SMITH"})
        results = response.context["results"]
        self.assertIsNone(results[0]["protest_url"])
        self.assertIsNone(results[0]["similar_url"])
        self.assertNotContains(response, "/brazos/protest/000000010003/")

    def test_export_accepts_a_zip_filter_that_starts_with_five_digits(self):
        PropertyAccount.objects.create(
            prop_id="000000010004", tax_year=2025, owner_name="ZIP NEIGHBOR", situs_zip="77845"
        )
        for zip_code, expected in {
            "77845": ["000000010002", "000000010004"],
            "77845-": ["000000010002"],
            "77845-80": ["000000010002"],
            "77845-8087": ["000000010002"],
        }.items():
            with self.subTest(zip_code=zip_code):
                response = self.client.get(reverse("brazos_export_csv"), {"zip_code": zip_code})
                self.assertEqual(response.status_code, 200)
                rows = csv.DictReader(StringIO(response.content.decode()))
                self.assertEqual(sorted(row["Prop ID"] for row in rows), expected)

    def test_export_refuses_a_part_of_a_zip(self):
        for zip_code in ("7784", "8087", "-8087"):
            with self.subTest(zip_code=zip_code):
                # The page finds the property, so only the export's own rule refuses it.
                page = self.client.get(reverse("brazos_index"), {"zip_code": zip_code})
                self.assertEqual(len(page.context["results"]), 1)
                response = self.client.get(reverse("brazos_export_csv"), {"zip_code": zip_code})
                self.assertEqual(response.status_code, 400)


class BrazosSearchRowLinksTests(TestCase):
    """Search rows link comparables and reports from one bulk readiness reading."""

    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025, outcome=SnapshotOutcome.PARTIAL, cad_source_year=2025
        )

    def owner(self, prop_id, *, located=True):
        PropertyAccount.objects.create(
            prop_id=prop_id,
            tax_year=2025,
            owner_name=f"LINKS OWNER {prop_id}",
            latitude=Decimal("30.6700000") if located else None,
            longitude=Decimal("-96.3700000"),
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=2025,
            living_area=None,
        )
        PropertyLand.objects.create(
            prop_id=prop_id, tax_year=2025, land_seq=1, acreage=Decimal("1.0000")
        )

    def search(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("brazos_index"), {"owner_name": "LINKS"})
        return response, len(queries)

    def test_links_follow_each_rows_comparable_readiness(self):
        self.owner("P1")
        self.owner("P2", located=False)

        response, _ = self.search()

        links = {
            row["prop_id"]: (row["similar_url"], row["protest_url"])
            for row in response.context["results"]
        }
        self.assertEqual(
            links,
            {
                "P1": (
                    reverse("brazos_similar_properties", args=["P1"]),
                    reverse("brazos_protest_analysis", args=["P1"]),
                ),
                "P2": (None, None),
            },
        )

    def test_a_page_of_rows_costs_the_same_queries_as_one_row(self):
        self.owner("P1")
        _, one = self.search()
        for index in range(2, 7):
            self.owner(f"P{index}", located=index % 2 == 0)

        response, many = self.search()

        self.assertEqual(len(response.context["results"]), 6)
        self.assertEqual(many, one)


class BrazosIndexNoDataLoadedTests(TestCase):
    """No PropertyAccount rows at all -- active_year() is None, so
    search_queryset() takes its "nothing loaded yet" branch."""

    def test_search_with_a_filter_renders_empty_results_not_an_error(self):
        response = self.client.get(reverse("brazos_index"), {"owner_name": "ANYONE"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["results"], [])

    def test_export_with_a_filter_renders_an_empty_csv_not_an_error(self):
        response = self.client.get(reverse("brazos_export_csv"), {"owner_name": "ANYONE"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])


class ProtestAnalysisViewTests(TestCase):
    def setUp(self):
        BrazosPropertySnapshot.objects.create(
            tax_year=2025,
            outcome=SnapshotOutcome.COMPLETED,
            cad_source_year=2025,
            gis_source_year=2025,
        )
        self.target = PropertyAccount.objects.create(
            prop_id="000000010013",
            tax_year=2025,
            owner_name="TARGET OWNER",
            situs_address="100 MAIN ST",
            latitude=Decimal("30.6700000"),
            longitude=Decimal("-96.3700000"),
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=2025,
            living_area=Decimal("2000"),
            assessed_value=Decimal("300000"),
            class_code="RV3",
            year_built=2005,
        )

    def test_unknown_prop_id_404s(self):
        response = self.client.get(reverse("brazos_protest_analysis", args=["NOPE"]))
        self.assertEqual(response.status_code, 404)

    def test_renders_an_explicit_evidence_unavailable_state_with_no_comps(self):
        response = self.client.get(reverse("brazos_protest_analysis", args=["000000010013"]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("three", response.context["error"])

    def test_missing_coordinates_renders_error_state(self):
        PropertyAccount.objects.create(prop_id="000000099999", tax_year=2025)
        response = self.client.get(reverse("brazos_protest_analysis", args=["000000099999"]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Coordinates", response.context["error"])

    def test_report_does_not_offer_a_score_threshold_without_report_ready_evidence(self):
        response = self.client.get(
            reverse("brazos_protest_analysis", args=["000000010013"]), {"min_score": "10"}
        )
        self.assertIn("three", response.context["error"])


def make_report_ready_subject() -> None:
    """Property 000000010010 in the 2025 snapshot, with four peers and a 2025 history record."""
    BrazosPropertySnapshot.objects.create(
        tax_year=2025,
        outcome=SnapshotOutcome.COMPLETED,
        cad_source_year=2025,
        gis_source_year=2025,
    )
    # The subject and four same-mode peers make the subject report-ready.
    for index in range(5):
        PropertyAccount.objects.create(
            prop_id=f"00000001001{index}",
            tax_year=2025,
            owner_name=f"OWNER {index}",
            situs_address=f"{100 + index} MAIN ST",
            latitude=Decimal("30.6700000") + Decimal(index) / 10000,
            longitude=Decimal("-96.3700000"),
            coordinate_source="bcad-certified-gis",
            coordinate_source_year=2025,
            living_area=Decimal("2000") + index * 50,
            assessed_value=Decimal("300000") + index * 5000,
            class_code="RV3",
            year_built=2005,
        )
    AssessmentHistory.objects.create(
        account_number="000000010010",
        tax_year=2025,
        county="brazos",
        assessed_value=Decimal("300000"),
    )


class CertifiedValueDetailTests(TestCase):
    """Both property pages list market value and the current year's cap amounts (#300)."""

    KEY = "000000010010"

    def setUp(self):
        make_report_ready_subject()

    def _property_details(self, route: str, **values: Decimal | None) -> list[tuple[str, str]]:
        """The value rows of the property details that ``route`` shows, as label and text."""
        PropertyAccount.objects.filter(prop_id=self.KEY).update(**values)
        response = self.client.get(reverse(route, args=[self.KEY]))
        self.assertEqual(response.status_code, 200)
        text = re.sub(r"\s+", " ", strip_tags(response.content.decode()))
        return re.findall(
            r"(Market Value|\w+(?: \w+)? Cap Reduction):? (\$[\d,]+|\N{EN DASH})", text
        )

    def _assert_both_pages_list(
        self, expected: list[tuple[str, str]], **values: Decimal | None
    ) -> None:
        for route in ("brazos_similar_properties", "brazos_protest_analysis"):
            with self.subTest(route=route):
                self.assertEqual(self._property_details(route, **values), expected)

    def test_market_value_and_homestead_cap_reduction(self):
        self._assert_both_pages_list(
            [("Market Value", "$676,378"), ("Homestead Cap Reduction", "$685")],
            total_value=Decimal("676378"),
            homestead_cap_amount=Decimal("685"),
            circuit_breaker_cap_amount=Decimal("0"),
        )

    def test_market_value_and_circuit_breaker_cap_reduction(self):
        self._assert_both_pages_list(
            [("Market Value", "$1,625,000"), ("Circuit Breaker Cap Reduction", "$616,669")],
            total_value=Decimal("1625000"),
            homestead_cap_amount=Decimal("0"),
            circuit_breaker_cap_amount=Decimal("616669"),
        )

    def test_a_property_held_by_both_caps_lists_both(self):
        # Real 2026 amounts of property 000000079622, the one row that has both.
        self._assert_both_pages_list(
            [
                ("Market Value", "$261,639"),
                ("Homestead Cap Reduction", "$142,541"),
                ("Circuit Breaker Cap Reduction", "$55,573"),
            ],
            total_value=Decimal("261639"),
            homestead_cap_amount=Decimal("142541"),
            circuit_breaker_cap_amount=Decimal("55573"),
        )

    def test_a_property_with_no_cap_lists_only_market_value(self):
        self._assert_both_pages_list(
            [("Market Value", "$2,237,952")],
            total_value=Decimal("2237952"),
            homestead_cap_amount=Decimal("0"),
            circuit_breaker_cap_amount=Decimal("0"),
        )

    def test_a_property_loaded_without_these_values_lists_none_of_them(self):
        self._assert_both_pages_list([], total_value=None)

    def test_cap_amounts_do_not_name_the_cap_in_the_history_table(self):
        PropertyAccount.objects.filter(prop_id=self.KEY).update(
            total_value=Decimal("400000"), homestead_cap_amount=Decimal("100000")
        )
        AssessmentHistory.objects.filter(account_number=self.KEY).update(
            appraised_value=Decimal("400000"), cap_account="Y"
        )
        response = self.client.get(reverse("brazos_protest_analysis", args=[self.KEY]))

        statuses = {row[0]: row[-1] for row in page_history_rows(response)}
        self.assertEqual(statuses["2025"], "Needs review")


class HistoryCoverageReasonPageTests(TestCase):
    """Both pages that show the history panel give a reason, not a category (#228)."""

    REASON = "BCAD's records for this year did not pass data checks."

    def setUp(self):
        make_report_ready_subject()
        BrazosHistoricalCoverage.objects.create(
            tax_year=2023,
            status=HistoricalCoverageStatus.UNAVAILABLE,
            failure_category="entity_info_preflight_failed",
        )

    def test_each_history_page_shows_the_reason_and_no_category(self):
        for route in ("brazos_similar_properties", "brazos_protest_analysis"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route, args=["000000010010"]))

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, escape(f"Unavailable: {self.REASON}"))
                self.assertNotContains(response, "entity_info_preflight_failed")


class HistoryYearWithNoRecordTests(TestCase):
    """The protest page and PDF never offer a cap verdict on a year with no record (#252)."""

    KEY = "000000010010"

    def setUp(self):
        make_report_ready_subject()
        for tax_year, failure_category in (
            (2023, "entity_info_preflight_failed"),
            (2022, "source_unavailable"),
        ):
            BrazosHistoricalCoverage.objects.create(
                tax_year=tax_year,
                status=HistoricalCoverageStatus.UNAVAILABLE,
                failure_category=failure_category,
            )
        # A stored record, though the county gave it no assessed value.
        AssessmentHistory.objects.create(
            account_number=self.KEY,
            tax_year=2021,
            county="brazos",
            assessed_value=None,
            appraised_value=Decimal("250000"),
        )

    def test_page_shows_dashes_for_the_changes_and_capped_value_of_a_year_with_no_record(self):
        response = self.client.get(reverse("brazos_protest_analysis", args=[self.KEY]))

        cells_after_the_first_value = {row[0]: row[2:] for row in page_history_rows(response)}
        for year in ("2024", "2023", "2022"):
            with self.subTest(year=year):
                self.assertEqual(cells_after_the_first_value[year], ["\N{EN DASH}"] * 4)

    def test_page_shows_a_dash_for_the_cap_status_of_a_year_with_no_record(self):
        response = self.client.get(reverse("brazos_protest_analysis", args=[self.KEY]))

        self.assertEqual(
            {row[0]: row[-1] for row in page_history_rows(response)},
            {
                "2025": "Needs review",
                "2024": "\N{EN DASH}",
                "2023": "\N{EN DASH}",
                "2022": "\N{EN DASH}",
                "2021": "Needs review",
            },
        )

    def test_pdf_states_the_coverage_of_a_year_with_no_record(self):
        response = self.client.get(reverse("brazos_protest_analysis_pdf", args=[self.KEY]))

        self.assertEqual(
            pdf_history_lines(response),
            [
                "2025: Assessed $300,000, YoY -, Capped $300,000, YoY -, Needs review",
                "2024: Not yet assessed",
                "2023: Unavailable: BCAD's records for this year did not pass data checks.",
                "2022: Unavailable: BCAD's certified records for this year could not be",
                "    retrieved.",
                "2021: Assessed -, YoY -, Capped -, YoY -, Needs review",
            ],
        )
