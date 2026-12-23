"""The history table states the capped value and its change beside the cap status (#305)."""

from __future__ import annotations

import re
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils.html import strip_tags

from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_pdf_comparable_cap import comps_best_first, pdf_pages
from counties.common.tests.test_shared_pages import (
    brazos_report_ready_subject,
    harris_report_ready_subject,
)
from counties.common.tests.test_shared_route_characterization import (
    page_history_rows,
    pdf_history_lines,
    pdf_lines,
)
from counties.harris.adapter import adapter as harris_adapter

DASH = "\N{EN DASH}"


def plain_text(markup: str) -> str:
    return " ".join(strip_tags(markup).split())


def add_year(county: str, key: str, tax_year: int, **values: str | None) -> None:
    """One stored history year. Values are whole dollars as text; ``None`` is not on record."""
    AssessmentHistory.objects.create(
        county=county,
        account_number=key,
        tax_year=tax_year,
        cap_account=values.pop("cap", None) or "",
        **{name: Decimal(value) if value else None for name, value in values.items()},
    )


class HarrisCappedValueTests(TestCase):
    KEY = "SHARED001"

    def setUp(self):
        harris_report_ready_subject()

    def page_rows(self) -> list[list[str]]:
        return page_history_rows(self.client.get(reverse("protest_analysis", args=[self.KEY])))

    def pdf_rows(self) -> list[str]:
        return pdf_history_lines(self.client.get(reverse("protest_analysis_pdf", args=[self.KEY])))

    def add_home_at_the_twenty_percent_cap(self):
        """The ticket's home: its capped value rose exactly 20%, its market value 66.67%."""
        add_year(
            "harris",
            self.KEY,
            2026,
            assessed_value="500000",
            appraised_value="300000",
            market_value="500000",
            cap="Y",
        )
        add_year(
            "harris",
            self.KEY,
            2025,
            assessed_value="300000",
            appraised_value="250000",
            market_value="300000",
            cap="N",
        )

    def test_page_shows_the_capped_value_and_its_change_with_the_cap_status(self):
        self.add_home_at_the_twenty_percent_cap()

        self.assertEqual(
            self.page_rows(),
            [
                ["2026", "$500,000", "66.67%", "$300,000", "20.00%", "Within cap Limit: 20%"],
                ["2025", "$300,000", DASH, "$250,000", DASH, "No cap applied"],
            ],
        )

    def test_pdf_shows_the_capped_value_and_its_change_with_the_cap_status(self):
        self.add_home_at_the_twenty_percent_cap()

        self.assertEqual(
            self.pdf_rows(),
            [
                "2026: Market $500,000, YoY 66.67%, Capped $300,000, YoY 20.00%, Within cap",
                "2025: Market $300,000, YoY -, Capped $250,000, YoY -, No cap applied",
            ],
        )

    def test_pdf_shows_dashes_for_a_year_with_no_capped_value(self):
        add_year(
            "harris", self.KEY, 2026, assessed_value="500000", market_value="500000", cap="Pending"
        )
        add_year("harris", self.KEY, 2025, assessed_value="300000", appraised_value="250000")

        self.assertEqual(
            self.pdf_rows()[0],
            "2026: Market $500,000, YoY 66.67%, Capped -, YoY -, Needs review",
        )

    def test_five_years_of_wide_values_keep_the_pdf_on_one_page(self):
        for tax_year in range(2022, 2027):
            value = 11_000_000 * 2 ** (tax_year - 2022)
            add_year(
                "harris",
                self.KEY,
                tax_year,
                assessed_value=str(value),
                appraised_value=str(value - 1000),
                market_value=str(value),
                cap="N",
            )

        with patch.object(harris_adapter, "find_comps", return_value=comps_best_first(50)):
            response = self.client.get(reverse("protest_analysis_pdf", args=[self.KEY]))

        self.assertEqual(len(pdf_history_lines(response)), 5)
        self.assertEqual(len(pdf_pages(response.content)), 1)

    def test_page_shows_dashes_for_a_year_with_no_capped_value(self):
        """The cap status measures market value for such a year; the row must not print that."""
        add_year(
            "harris", self.KEY, 2026, assessed_value="500000", market_value="500000", cap="Pending"
        )
        add_year(
            "harris",
            self.KEY,
            2025,
            assessed_value="300000",
            appraised_value="250000",
            market_value="300000",
            cap="N",
        )

        self.assertEqual(
            self.page_rows()[0], ["2026", "$500,000", "66.67%", DASH, DASH, "Needs review"]
        )

    def test_page_shows_no_capped_change_when_the_prior_year_has_no_capped_value(self):
        """The capped value is on record, but the only prior value is a market value."""
        add_year(
            "harris",
            self.KEY,
            2026,
            assessed_value="500000",
            appraised_value="330000",
            market_value="500000",
            cap="N",
        )
        add_year("harris", self.KEY, 2025, assessed_value="400000", market_value="400000")

        self.assertEqual(
            self.page_rows()[0],
            ["2026", "$500,000", "25.00%", "$330,000", DASH, "No cap applied"],
        )

    def test_page_measures_the_capped_change_from_the_prior_value_hcad_records(self):
        """HCAD records last year's capped value on this year's row, so no 2025 row is needed."""
        add_year(
            "harris",
            self.KEY,
            2026,
            assessed_value="500000",
            appraised_value="330000",
            market_value="500000",
            prior_appraised_value="300000",
            cap="Y",
        )

        self.assertEqual(
            self.page_rows(),
            [["2026", "$500,000", DASH, "$330,000", "10.00%", "Within cap Limit: 10%"]],
        )


class BrazosCappedValueTests(TestCase):
    """BCAD's assessed value is already after any cap; its appraised value is before it."""

    KEY = "000000010013"

    def setUp(self):
        brazos_report_ready_subject()

    def page_rows(self) -> list[list[str]]:
        response = self.client.get(reverse("brazos_protest_analysis", args=[self.KEY]))
        return page_history_rows(response)

    def add_capped_home(self):
        """The real 2025 values of property 000000010013, held $685 below its appraised value.

        2024 is made up. The appraised value rose 5.78% and the capped value 10.28%.
        """
        add_year(
            "brazos",
            self.KEY,
            2025,
            assessed_value="242613",
            appraised_value="243298",
            market_value="676378",
            cap="Y",
        )
        add_year(
            "brazos",
            self.KEY,
            2024,
            assessed_value="220000",
            appraised_value="230000",
            market_value="600000",
            cap="Y",
        )

    def test_page_shows_the_value_after_the_cap_never_the_appraised_one(self):
        self.add_capped_home()

        self.assertEqual(
            self.page_rows()[:3],
            [
                ["2025", "$242,613", "10.28%", "$242,613", "10.28%", "Needs review"],
                ["2024", "$220,000", DASH, "$220,000", DASH, "Needs review"],
                ["2023", f"{DASH} Not yet assessed", DASH, DASH, DASH, DASH],
            ],
        )

    def test_pdf_says_the_assessed_value_is_after_any_cap(self):
        self.add_capped_home()

        response = self.client.get(reverse("brazos_protest_analysis_pdf", args=[self.KEY]))

        self.assertIn("Assessment History (assessed value is after any cap)", pdf_lines(response))
        self.assertEqual(
            pdf_history_lines(response)[:3],
            [
                "2025: Assessed $242,613, YoY 10.28%, Capped $242,613, YoY 10.28%, Needs review",
                "2024: Assessed $220,000, YoY -, Capped $220,000, YoY -, Needs review",
                "2023: Not yet assessed",
            ],
        )


class HistoryValueLabelTests(TestCase):
    """The chart title and headings say which values are market values and which are after a cap."""

    def panel(self, route: str, key: str) -> tuple[str, list[str]]:
        """The chart title and table headings of a page's Assessment History panel."""
        response = self.client.get(reverse(route, args=[key]))
        self.assertEqual(response.status_code, 200)
        panel = response.content.decode().split("Assessment History</h", 1)[1]
        title, headings = panel.split("<svg", 1)[0], panel.split("</thead>", 1)[0]
        return (
            plain_text(title.rpartition("<p")[2].partition(">")[2]),
            [plain_text(cell) for cell in re.findall(r"<th\b.*?</th>", headings, flags=re.S)],
        )

    def test_harris_calls_its_assessed_value_market_value(self):
        harris_report_ready_subject()
        add_year("harris", "SHARED001", 2026, assessed_value="500000", appraised_value="300000")

        self.assertEqual(
            self.panel("protest_analysis", "SHARED001"),
            (
                "Market Value Trend",
                [
                    "Tax Year",
                    "Market Value",
                    "Market YoY Change",
                    "Capped Value",
                    "Capped YoY Change",
                    "Cap Status",
                ],
            ),
        )
        self.assertEqual(
            self.panel("similar_properties", "SHARED001"),
            ("Market Value Trend", ["Tax Year", "Market Value"]),
        )

    def test_brazos_calls_its_assessed_value_a_value_after_any_cap(self):
        brazos_report_ready_subject()
        add_year("brazos", "000000010013", 2025, assessed_value="242613", appraised_value="243298")

        self.assertEqual(
            self.panel("brazos_protest_analysis", "000000010013"),
            (
                "Assessed Value Trend (after any cap)",
                [
                    "Tax Year",
                    "Assessed Value (after any cap)",
                    "Assessed YoY Change",
                    "Capped Value",
                    "Capped YoY Change",
                    "Cap Status",
                ],
            ),
        )
        self.assertEqual(
            self.panel("brazos_similar_properties", "000000010013"),
            (
                "Assessed Value Trend (after any cap)",
                ["Tax Year", "Assessed Value (after any cap)"],
            ),
        )
