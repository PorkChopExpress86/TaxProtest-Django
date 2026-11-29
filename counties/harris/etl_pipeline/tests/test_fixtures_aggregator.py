"""Room counts from fixtures.txt when HCAD repeats a building's room type."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from counties.harris.etl_pipeline.fixtures_aggregator import FixturesAggregator

_HEADER = "acct\tbld_num\ttype\ttype_dscr\tunits\n"


def _write_fixtures(directory: str, rows: str) -> Path:
    path = Path(directory) / "fixtures.txt"
    path.write_text(_HEADER + rows, encoding="utf-8")
    return path


class ConflictingRoomCountTests(SimpleTestCase):
    def _aggregate(self, rows: str) -> FixturesAggregator:
        aggregator = FixturesAggregator()
        with TemporaryDirectory() as directory:
            aggregator.load_fixtures_file(_write_fixtures(directory, rows))
        return aggregator

    def test_a_conflicting_bedroom_count_is_unknown_and_other_counts_survive(self) -> None:
        aggregator = self._aggregate(
            "P1\t1\tRMB\tRoom:  Bedroom\t3.00\n"
            "P1\t1\tRMF\tRoom:  Full Bath\t2.00\n"
            "P1\t1\tRMB\tRoom:  Bedroom\t1.00\n"
            "P1\t1\tRMB\tRoom:  Bedroom\t3.00\n"
        )

        self.assertEqual(aggregator.get_bedroom_count("P1", 1), 0)
        self.assertEqual(aggregator.get_bathroom_count("P1", 1), 2.0)
        self.assertEqual(aggregator.fixture_fields[("P1", 1)], frozenset({"full_baths"}))

    def test_a_conflicting_full_or_half_bath_count_makes_the_bathroom_total_unknown(self) -> None:
        for conflicting, known in (("RMF", "half_baths"), ("RMH", "full_baths")):
            with self.subTest(conflicting=conflicting):
                aggregator = self._aggregate(
                    "P1\t1\tRMB\tRoom:  Bedroom\t3.00\n"
                    "P1\t1\tRMF\tRoom:  Full Bath\t2.00\n"
                    "P1\t1\tRMH\tRoom:  Half Bath\t1.00\n"
                    f"P1\t1\t{conflicting}\tRoom\t4.00\n"
                )

                self.assertEqual(aggregator.get_bedroom_count("P1", 1), 3)
                self.assertEqual(aggregator.get_bathroom_count("P1", 1), 0.0)
                self.assertEqual(
                    aggregator.fixture_fields[("P1", 1)], frozenset({"bedrooms", known})
                )

    def test_a_repeated_room_count_with_the_same_units_is_kept(self) -> None:
        aggregator = self._aggregate(
            "P1\t1\tRMB\tRoom:  Bedroom\t3.00\n" "P1\t1\tRMB\tRoom:  Bedroom\t3\n"
        )

        self.assertEqual(aggregator.get_bedroom_count("P1", 1), 3)

    def test_a_row_that_does_not_match_the_header_is_left_out_like_validation_does(
        self,
    ) -> None:
        # A row with a stray extra field still has a number in the units column, but
        # validation counts it invalid, so it must not set or conflict a room count.
        aggregator = self._aggregate(
            "P1\t1\tRMB\tRoom:  Bedroom\t3.00\n"
            "P1\t1\tRMB\tRoom:  Bedroom\t5.00\tstray\n"
            "P2\t1\tRMB\tRoom:  Bedroom\t4.00\tstray\n"
        )

        self.assertEqual(aggregator.get_bedroom_count("P1", 1), 3)
        self.assertEqual(aggregator.conflicting_fields, {})
        self.assertNotIn(("P2", 1), aggregator.fixture_fields)

    def test_non_finite_units_are_rejected_and_quotes_do_not_swallow_rows(self) -> None:
        aggregator = FixturesAggregator()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixtures.txt"
            path.write_text(
                _HEADER
                + 'P1\t1\tRMB\tRoom: "Bedroom\t3.00\n'
                + "P2\t1\tRMB\tRoom:  Bedroom\tNaN\n"
                + "P3\t1\tRMB\tRoom:  Bedroom\tinf\n"
                + "P4\t1\tRMB\tRoom:  Bedroom\t2.00\n",
                encoding="latin-1",
            )
            aggregator.load_fixtures_file(path)

        self.assertEqual(aggregator.get_bedroom_count("P1", 1), 3)
        self.assertEqual(aggregator.get_bedroom_count("P4", 1), 2)
        self.assertNotIn(("P2", 1), aggregator.fixture_fields)
        self.assertNotIn(("P3", 1), aggregator.fixture_fields)
