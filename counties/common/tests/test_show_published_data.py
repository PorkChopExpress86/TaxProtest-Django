"""``show_published_data`` says what each county has published, and changes nothing."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext

from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount
from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import TaxUnitRate

NOTHING = [
    "brazoria: nothing recorded as published",
    "brazoria tax rates: none",
    "brazos: nothing recorded as published",
    "brazos tax rates: none",
    "harris: nothing recorded as published",
    "harris tax rates: none",
]


def output() -> list[str]:
    stdout = StringIO()
    call_command("show_published_data", stdout=stdout)
    return stdout.getvalue().splitlines()


def candidate(county: str, state: str = CandidateState.PUBLISHED, **fields) -> ImportCandidate:
    operation = ImportOperation.objects.create(county=county, intent="full")
    return ImportCandidate.objects.create(
        county=county,
        operation=operation,
        state=state,
        storage_schema=f"c_{operation.pk.hex}",
        **fields,
    )


def snapshot(year: int, outcome: str = "completed", *, active: bool = True) -> None:
    BrazosPropertySnapshot.objects.create(
        tax_year=year, outcome=outcome, cad_source_year=year, is_active=active
    )


def rates(county: str, year: int, count: int) -> None:
    TaxUnitRate.objects.bulk_create(
        TaxUnitRate(
            county=county, tax_year=year, tax_unit_code=f"U{n}", adopted_rate=Decimal("0.004")
        )
        for n in range(count)
    )


class ShowPublishedDataTests(TransactionTestCase):
    def assert_line(self, county: str, text: str) -> None:
        """``county`` has this line, and the lines of the other counties say nothing."""
        expected = [
            f"{county}: {text}" if line.startswith(f"{county}:") else line for line in NOTHING
        ]
        self.assertEqual(output(), expected)

    def test_an_empty_database_has_nothing_for_every_county(self):
        self.assertEqual(output(), NOTHING)

    def test_the_active_snapshot_gives_the_year_and_the_outcome(self):
        snapshot(2025, "partial", active=False)
        snapshot(2026)
        candidate("brazos", published_at=datetime(2026, 12, 27, 5, tzinfo=UTC))

        self.assert_line("brazos", "published 2026, completed, on 2026-12-27")

    def test_a_partial_snapshot_is_named_as_one(self):
        snapshot(2026, "partial")
        candidate("brazos", published_at=datetime(2026, 12, 27, 5, tzinfo=UTC))

        self.assert_line("brazos", "published 2026, partial, on 2026-12-27")

    def test_a_snapshot_without_a_candidate_has_no_date(self):
        snapshot(2026)

        self.assert_line("brazos", "published 2026, completed")

    def test_a_county_without_an_outcome_leaves_it_out(self):
        candidate(
            "harris",
            property_source_year=2026,
            published_at=datetime(2026, 12, 20, 5, tzinfo=UTC),
        )

        self.assert_line("harris", "published 2026, on 2026-12-20")

    def test_each_county_has_its_own_date(self):
        snapshot(2026)  # published without a candidate, so its day is unknown
        candidate(
            "harris",
            property_source_year=2026,
            published_at=datetime(2026, 12, 20, 5, tzinfo=UTC),
        )

        lines = output()

        self.assertIn("brazos: published 2026, completed", lines)
        self.assertIn("harris: published 2026, on 2026-12-20", lines)

    def test_an_unknown_publication_time_leaves_out_the_date(self):
        candidate("harris", property_source_year=2026)

        self.assert_line("harris", "published 2026")

    def test_an_unknown_year_is_said(self):
        candidate("harris", published_at=datetime(2026, 12, 20, 5, tzinfo=UTC))

        self.assert_line("harris", "published, year not recorded, on 2026-12-20")

    def test_candidates_that_are_not_published_change_nothing(self):
        others = [state for state in CandidateState if state != CandidateState.PUBLISHED]
        for county in ("brazoria", "brazos", "harris"):
            for state in others:
                candidate(
                    county,
                    state,
                    property_source_year=2027,
                    published_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
        self.assertEqual(output(), NOTHING)

        snapshot(2026)
        self.assert_line("brazos", "published 2026, completed")

    def test_rates_are_counted_for_each_county_and_year_newest_first(self):
        rates("brazos", 2025, 1)
        rates("brazos", 2026, 2)
        rates("harris", 2026, 3)

        lines = output()

        self.assertIn("brazos tax rates: 2026 (2), 2025 (1)", lines)
        self.assertIn("harris tax rates: 2026 (3)", lines)
        self.assertIn("brazoria tax rates: none", lines)

    def test_the_number_of_queries_does_not_grow_with_the_data(self):
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                output()
            return len(captured)

        snapshot(2026)
        rates("brazos", 2026, 1)
        before = queries()

        PropertyAccount.objects.bulk_create(
            PropertyAccount(prop_id=f"{n:012}", tax_year=2026) for n in range(20)
        )
        rates("brazos", 2025, 20)

        self.assertEqual(queries(), before)

    def test_it_answers_during_an_import_and_stores_no_operation(self):
        def in_another_session() -> list[str]:
            try:
                return output()
            finally:
                connection.close()

        # A session can take its own advisory lock again, so the command needs one of its own. The
        # import ends before the pool does, so a command that waits for its lock fails here.
        with ThreadPoolExecutor(1) as pool, audited_operation("brazos", "full"):
            self.assertEqual(pool.submit(in_another_session).result(timeout=10), NOTHING)

        self.assertEqual(ImportOperation.objects.count(), 1)
