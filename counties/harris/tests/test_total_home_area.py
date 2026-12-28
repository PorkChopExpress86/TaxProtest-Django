"""A Harris home's area is the total of its buildings, in the search and on every page.

HCAD's value covers all of a home's buildings, so the value per sqft, the area window and the
living-area score all use ``PropertyRecord.building_area``. The first active building's heated area
stands in when there is no total (issues #547 and #558).
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from html import unescape

from bs4 import BeautifulSoup
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import strip_tags

from counties.common.tests.similarity_scenarios import harris_property
from counties.common.tests.test_shared_route_characterization import pdf_lines
from counties.harris.adapter import HARRIS_PROFILE, adapter
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.similarity import find_similar_properties

SUBJECT = "HS0000000001"
#: A total area that HCAD does not have.
NO_TOTALS = (None, Decimal("0"))


def add_home(
    account_number: str, *areas: int | None, total: int | Decimal | None | str = "sum", **fields
) -> PropertyRecord:
    """A home near the subject with one building for each heated area, alike in all other facts."""
    if total == "sum":
        total = sum(area or 0 for area in areas)
    record = harris_property(account_number, building=None, building_area=total, **fields)
    for number, area in enumerate(areas, start=1):
        BuildingDetail.objects.create(
            property=record,
            account_number=account_number,
            building_number=number,
            building_type="A1",
            quality_code="A",
            condition_code="Good",
            year_built=2005,
            heat_area=area,
            stories=Decimal("2.0"),
            bedrooms=4,
            bathrooms=Decimal("2.5"),
            is_active=True,
        )
    return record


def found_area_similarity() -> dict[str, float | None]:
    """Each home the search finds for the subject, with the similarity of its living area."""
    return {
        result["property"].account_number: next(
            (
                component["similarity"]
                for component in result["score_breakdown"]
                if component["name"] == "living_area"
            ),
            None,
        )
        for result in find_similar_properties(SUBJECT, min_score=0.0)
    }


class SearchByTotalAreaTests(TestCase):
    """The 50%-150% window and the living-area score, through the public search."""

    def test_a_candidate_with_several_buildings_is_judged_by_their_total(self):
        add_home(SUBJECT, 2000)
        add_home("HSAME", 1000, 1000)
        add_home("HLARGER", 600, 2400)
        add_home("HOUTSIDE", 2000, 3000)

        self.assertEqual(found_area_similarity(), {"HSAME": 1.0, "HLARGER": 0.06})

    def test_a_subject_with_several_buildings_is_judged_by_their_total(self):
        add_home(SUBJECT, 2000, 1000)
        add_home("HSAME", 3000)
        add_home("HLOWEND", 1500)
        add_home("HHIGHEND", 4500)
        add_home("HOUTSIDE", 1400)

        found = found_area_similarity()

        self.assertEqual(set(found), {"HSAME", "HLOWEND", "HHIGHEND"})
        self.assertEqual(found["HSAME"], 1.0)

    def test_without_totals_the_first_active_building_decides(self):
        for total in NO_TOTALS:
            with self.subTest(total=total):
                PropertyRecord.objects.all().delete()
                add_home(SUBJECT, 2000, 7000, total=total)
                add_home("HLOWEND", 1000, total=total)
                add_home("HHIGHEND", 3000, total=total)
                add_home("HOUTSIDE", 3001, total=total)
                add_home("HNOAREA", None, total=total)
                add_home("HFIRSTLARGE", 9000, 2000, total=total)

                found = found_area_similarity()
                self.assertEqual(found, {"HLOWEND": 0.06, "HHIGHEND": 0.06})

                BuildingDetail.objects.filter(
                    account_number="HFIRSTLARGE", building_number=1
                ).update(is_active=False)

                self.assertEqual(found_area_similarity(), {**found, "HFIRSTLARGE": 1.0})

    def test_totals_are_compared_when_no_building_has_an_area(self):
        add_home(SUBJECT, None, total=2000)
        add_home("HSAME", None, total=2000)

        self.assertEqual(found_area_similarity(), {"HSAME": 1.0})

    def test_a_candidate_without_an_active_building_is_not_found(self):
        add_home(SUBJECT, 2000)
        add_home("HSAME", 2000)
        add_home("HNOBUILDING", total=2000)

        self.assertEqual(found_area_similarity(), {"HSAME": 1.0})

    def test_a_subject_without_an_area_has_no_window(self):
        for total in NO_TOTALS:
            with self.subTest(total=total):
                PropertyRecord.objects.all().delete()
                add_home(SUBJECT, None, total=total)
                add_home("HLARGE", 9000)

                self.assertEqual(found_area_similarity(), {"HLARGE": None})

    def test_the_distance_searches_do_not_read_the_buildings(self):
        add_home(SUBJECT, 2000)
        add_home("HSAME", 2000)

        # Both radii are searched, because one home does not fill the cap.
        with CaptureQueriesContext(connection) as queries, self.assertNumQueries(7):
            found_area_similarity()

        searches = [query["sql"] for query in queries if "ACOS(" in query["sql"]]
        self.assertEqual(len(searches), 2)
        for sql in searches:
            self.assertNotIn("data_buildingdetail", sql)


def add_neighbours(*areas: int, value: int, total: int | Decimal | None | str = "sum") -> None:
    """Four homes alike beside the subject: a report needs three and a pool of four."""
    for number in range(1, 5):
        add_home(
            f"HN000000000{number}",
            *areas,
            total=total,
            assessed_value=Decimal(value),
            lat_offset=f"0.00{number}",
        )


class ReportByTotalAreaTests(TestCase):
    """Value per sqft and savings, through the real search and every page."""

    def get(self, name: str):
        response = self.client.get(reverse(name, args=[SUBJECT]))
        self.assertEqual(response.status_code, 200)
        return response

    def page_text(self, response) -> str:
        return " ".join(unescape(strip_tags(response.content.decode())).split())

    def csv_rows(self) -> list[dict[str, str]]:
        response = self.get("protest_analysis_export")
        return list(csv.DictReader(io.StringIO(response.content.decode())))

    def assert_equity(self, *, per_sqft: float, median: float, savings: float) -> None:
        equity = self.get("protest_analysis").context["equity"]
        self.assertEqual(equity.subject_value_per_sqft, per_sqft)
        self.assertEqual(equity.median_comp_value_per_sqft, median)
        self.assertEqual(equity.estimated_savings, savings)

    def add_subject_with_two_buildings(self) -> None:
        value = Decimal("600000")
        add_home(SUBJECT, 2000, 1000, assessed_value=value, value=value)
        add_neighbours(2000, value=400000)

    def test_a_home_with_two_buildings_claims_no_savings_that_do_not_exist(self):
        self.add_subject_with_two_buildings()

        self.assert_equity(per_sqft=200.0, median=200.0, savings=0.0)
        report = self.get("protest_analysis")
        text = self.page_text(report)
        self.assertEqual(report.context["equity"].median_assessed_value, Decimal("600000"))
        self.assertIn("3,000 sqft", text)
        self.assertIn("At or Below Comparable Median", text)
        self.assertIn("comparables do not support a reduction", text)
        self.assertNotIn("Estimated value reduction", text)
        self.assertIn("Living Area: 3,000 sqft", pdf_lines(self.get("protest_analysis_pdf")))

    def test_the_comparables_page_of_a_home_with_two_buildings(self):
        self.add_subject_with_two_buildings()

        response = self.get("similar_properties")

        self.assertIn("Living Area: 3,000 sqft", self.page_text(response))
        self.assertEqual(response.context["recommendation"].level, "neutral")

    def test_comparables_with_two_buildings_do_not_hide_a_saving(self):
        add_home(SUBJECT, 2000, assessed_value=Decimal("500000"))
        add_neighbours(2000, 1000, value=600000)

        self.assert_equity(per_sqft=250.0, median=200.0, savings=100000.0)
        self.assertEqual(
            [(row["living_area_sqft"], row["value_per_sqft"]) for row in self.csv_rows()],
            [("3000", "200.00")] * 4,
        )

    def test_the_search_page_and_the_report_agree(self):
        self.add_subject_with_two_buildings()

        [row] = adapter.search_rows(PropertyRecord.objects.filter(account_number=SUBJECT))

        report = self.get("protest_analysis")
        self.assertEqual(row["ppsf"], 200.0)
        self.assertEqual(report.context["subject"].value_per_sqft, row["ppsf"])

    def test_without_totals_the_report_uses_the_first_building(self):
        for total in NO_TOTALS:
            with self.subTest(total=total):
                PropertyRecord.objects.all().delete()
                add_home(SUBJECT, 2000, 1000, total=total, assessed_value=Decimal("600000"))
                add_neighbours(2500, 1000, value=500000, total=total)

                self.assert_equity(per_sqft=300.0, median=200.0, savings=200000.0)
                self.assertEqual({row["living_area_sqft"] for row in self.csv_rows()}, {"2500"})


class SearchResultAreaTests(TestCase):
    """The area and the value per sqft of a search row, on the page and in its CSV (issue #559)."""

    def page_rows(self, **sort: str) -> dict[str, dict[str, str]]:
        """What each row of the search page prints, by account number and column label."""
        page = self.client.get(reverse("index"), {"zip_code": "77040", **sort})
        labels = [column.label for column in HARRIS_PROFILE.search_columns]
        rows = {}
        for row in BeautifulSoup(page.content, "html.parser").select("tbody tr"):
            cells = [" ".join(cell.get_text().split()) for cell in row.select("td")]
            rows[cells[0]] = dict(zip(labels, cells, strict=False))
        return rows

    def csv_rows(self, **sort: str) -> dict[str, dict[str, str]]:
        export = self.client.get(reverse("export_csv"), {"zip_code": "77040", **sort})
        rows = csv.DictReader(io.StringIO(export.content.decode()))
        return {row["Account Number"]: row for row in rows}

    def assert_shown(self, account: str, *, page: tuple[str, str], file: tuple[str, str]) -> None:
        shown, exported = self.page_rows()[account], self.csv_rows()[account]
        self.assertEqual((shown["Bldg Area"], shown["$/SF"]), page)
        self.assertEqual((exported["Building Area (sqft)"], exported["Price per sqft"]), file)

    def add_homes_without_a_total(self, total: Decimal | None) -> tuple[str, ...]:
        """Homes worth 400,000 whose first active building has 2,000 sqft."""
        PropertyRecord.objects.all().delete()
        value = Decimal("400000")
        add_home("HONE", 2000, total=total, assessed_value=value)
        add_home("HTWO", 2000, 1000, total=total, assessed_value=value)
        add_home("HINACTIVE", 9000, 2000, 1000, total=total, assessed_value=value)
        BuildingDetail.objects.filter(account_number="HINACTIVE", building_number=1).update(
            is_active=False
        )
        return "HONE", "HTWO", "HINACTIVE"

    def test_without_a_total_a_row_has_the_area_of_the_first_active_building(self):
        for total in NO_TOTALS:
            for account in self.add_homes_without_a_total(total):
                with self.subTest(total=total, account=account):
                    self.assert_shown(account, page=("2,000", "$200.00"), file=("2000.00", "200.0"))

    def test_without_a_total_a_row_has_the_value_per_sqft_of_the_report(self):
        for total in NO_TOTALS:
            for account in self.add_homes_without_a_total(total):
                with self.subTest(total=total, account=account):
                    [row] = adapter.search_rows(
                        PropertyRecord.objects.filter(account_number=account)
                    )
                    subject = adapter.get_subject(account)

                    self.assertEqual(subject.value_per_sqft, 200.0)
                    self.assertEqual(row["ppsf"], subject.value_per_sqft)

    def test_a_total_comes_before_the_first_building(self):
        add_home("HTOTAL", 2000, total=3000, assessed_value=Decimal("600000"))

        self.assert_shown("HTOTAL", page=("3,000", "$200.00"), file=("3000.00", "200.0"))

    def test_without_any_area_a_row_has_none(self):
        for total in NO_TOTALS:
            with self.subTest(total=total):
                PropertyRecord.objects.all().delete()
                add_home("HNOBUILDING", total=total)
                add_home("HEMPTY", None, total=total)
                add_home("HZEROAREA", 0, total=total)
                # The report does not look past the first building either.
                add_home("HSECOND", None, 2000, total=total)

                for account in ("HNOBUILDING", "HEMPTY", "HZEROAREA", "HSECOND"):
                    with self.subTest(account=account):
                        self.assert_shown(account, page=("–", "–"), file=("", ""))

    def test_the_total_and_not_the_shown_area_sorts_the_rows(self):
        add_home("H3000", 3000)
        add_home("HEMPTY", 2000, total=None)
        add_home("HZERO", 2000, total=Decimal("0"))
        add_home("H1500", 1500)

        for direction, order in (
            ("asc", ["HZERO", "H1500", "H3000", "HEMPTY"]),
            ("desc", ["HEMPTY", "H3000", "H1500", "HZERO"]),
        ):
            with self.subTest(direction=direction):
                sort = {"sort": "building_area", "dir": direction}
                self.assertEqual(list(self.page_rows(**sort)), order)
                self.assertEqual(list(self.csv_rows(**sort)), order)

    def test_homes_without_a_total_cost_no_query_of_their_own(self):
        for number in range(5):
            add_home(f"HZERO{number}", 2000, 1000, total=Decimal("0"))

        with self.assertNumQueries(7):
            self.assertEqual(len(self.page_rows()), 5)
        with self.assertNumQueries(6):
            self.assertEqual(len(self.csv_rows()), 5)
