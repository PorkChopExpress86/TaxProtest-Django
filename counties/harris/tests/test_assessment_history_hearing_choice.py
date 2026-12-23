"""Which file's values a Harris history row takes when the account had a hearing (#331).

Each case runs the real ``import_assessment_history`` on small zips and reads the stored row.
Values are written as assessed / appraised, the two columns a row takes from one file.
"""

from __future__ import annotations

from decimal import Decimal
from typing import NamedTuple

from counties.common.tax_models import AssessmentHistory
from counties.common.tests.test_history_difference import SurfaceTestCase, harris_home
from counties.common.tests.test_shared_route_characterization import HARRIS
from counties.harris.tests.test_assessment_history_sources import (
    HEARING,
    HEARING_MEMBER,
    REAL_ACCOUNT,
    REAL_MEMBER,
    HistorySourcesTestCase,
)

ACCOUNT = "ACCT1"


class PropertyRow(NamedTuple):
    """An account's row in the property file; ``""`` is a value the file leaves empty."""

    assessed: str
    appraised: str
    market: str


class HearingRow(NamedTuple):
    """One of the account's rows in the hearing file: its final values."""

    market: str
    appraised: str


class HearingChoiceTestCase(HistorySourcesTestCase):
    account = ACCOUNT

    def write_files(self, listed: PropertyRow | None, *hearings: HearingRow) -> None:
        """Write both zips. Another account keeps the property file from being empty."""
        rows = [("OTHER", PropertyRow("1", "1", "1"))]
        if listed is not None:
            rows.append((self.account, listed))
        self.write_archive(
            2026,
            REAL_ACCOUNT,
            REAL_MEMBER,
            "acct\tyr\tassessed_val\ttot_appr_val\ttot_mkt_val\n"
            + "".join("\t".join((account, "2026", *row)) + "\n" for account, row in rows),
        )
        self.write_archive(
            2026,
            HEARING,
            HEARING_MEMBER,
            "acct\tTax_Year\tFinal_Market_Value\tFinal_Appraised_Value\n"
            + "".join("\t".join((self.account, "2026", *row)) + "\n" for row in hearings),
        )

    def stored(self) -> AssessmentHistory:
        return AssessmentHistory.objects.get(
            county="harris", account_number=self.account, tax_year=2026
        )

    def assert_stores(
        self,
        assessed: str,
        appraised: str,
        *,
        listed: PropertyRow | None,
        hearings: tuple[HearingRow, ...],
    ) -> None:
        self.use_new_roots()
        self.write_files(listed, *hearings)

        self.run_import()

        row = self.stored()
        expected = tuple(Decimal(value) if value else None for value in (assessed, appraised))
        self.assertEqual((row.assessed_value, row.appraised_value), expected)
        # The property file's market value is stored whichever file wins.
        market = Decimal(listed.market) if listed is not None and listed.market else None
        self.assertEqual(row.market_value, market)


class HearingChoiceTests(HearingChoiceTestCase):
    def test_a_property_value_lowered_after_the_hearing_is_kept(self):
        self.assert_stores(
            "300",
            "280",
            listed=PropertyRow("300", "280", "300"),
            hearings=(HearingRow("320", "300"),),
        )

    def test_the_last_hearing_row_with_both_values_counts(self):
        rows = (HearingRow("295", "275"), HearingRow("290", "270"), HearingRow("", ""))
        for listed in (PropertyRow("300", "280", "300"), None):
            with self.subTest(listed=listed):
                self.assert_stores("290", "270", listed=listed, hearings=rows)

    def test_without_a_complete_hearing_row_an_account_only_in_that_file_takes_its_last(self):
        self.assert_stores(
            "", "270", listed=None, hearings=(HearingRow("290", ""), HearingRow("", "270"))
        )

    def test_a_hearing_at_or_below_the_property_market_value_is_taken_whole(self):
        for name, assessed, appraised, listed, hearing in (
            ("lower", "300", "280", PropertyRow("320", "300", "320"), HearingRow("300", "280")),
            (
                "equal, cap up",
                "300",
                "300",
                PropertyRow("300", "250", "300"),
                HearingRow("300", "300"),
            ),
            (
                "equal, cap down",
                "300",
                "260",
                PropertyRow("300", "280", "300"),
                HearingRow("300", "260"),
            ),
        ):
            with self.subTest(name):
                self.assert_stores(assessed, appraised, listed=listed, hearings=(hearing,))

    def test_farm_land_is_compared_by_market_value(self):
        """Its ``assessed_val`` is far below market value, so comparing that would drop the hearing."""
        self.assert_stores(
            "500", "10", listed=PropertyRow("10", "10", "500"), hearings=(HearingRow("500", "10"),)
        )

    def test_without_a_market_value_the_assessed_value_is_compared(self):
        listed = PropertyRow("300", "280", "")

        self.assert_stores("300", "280", listed=listed, hearings=(HearingRow("320", "300"),))
        self.assert_stores("290", "270", listed=listed, hearings=(HearingRow("290", "270"),))

    def test_a_hearing_with_only_one_final_value_does_not_count(self):
        for hearing in (HearingRow("290", ""), HearingRow("", "270")):
            with self.subTest(hearing=hearing):
                self.assert_stores(
                    "300", "280", listed=PropertyRow("300", "280", "300"), hearings=(hearing,)
                )

    def test_a_property_row_without_both_values_takes_the_hearing(self):
        for name, assessed, appraised, listed, hearing in (
            ("none at all", "300", "280", PropertyRow("", "", ""), HearingRow("300", "280")),
            ("market only", "320", "300", PropertyRow("", "", "300"), HearingRow("320", "300")),
            ("no appraised", "320", "300", PropertyRow("300", "", "300"), HearingRow("320", "300")),
        ):
            with self.subTest(name):
                self.assert_stores(assessed, appraised, listed=listed, hearings=(hearing,))


class LoweredValueReportTests(HearingChoiceTestCase, SurfaceTestCase):
    account = HARRIS.key

    def test_a_home_whose_value_was_lowered_after_the_hearing_shows_no_difference(self):
        harris_home(market="300", taxed="280")
        self.write_files(PropertyRow("300", "280", "300"), HearingRow("320", "300"))

        self.run_import()

        self.assertEqual(self.stored().assessed_value, Decimal("300"))
        self.assert_no_surface_states_a_difference(HARRIS)
