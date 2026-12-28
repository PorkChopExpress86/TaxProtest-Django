"""Room counts and story heights that ``hcad_fast`` reads from fixtures.txt."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import hcad_fast
from django.test import SimpleTestCase

from counties.harris.etl_pipeline.fixtures_aggregator import FixturesAggregator
from counties.harris.etl_pipeline.tests.fixtures_oracle import PythonFixturesOracle

_HEADER = "acct\tbld_num\ttype\ttype_dscr\tunits\n"


def _write_fixtures(directory: str, rows: str, *, encoding: str = "utf-8") -> Path:
    path = Path(directory) / "fixtures.txt"
    path.write_bytes((_HEADER + rows).encode(encoding))
    return path


def _write_bytes(directory: str, payload: bytes) -> Path:
    path = Path(directory) / "fixtures.txt"
    path.write_bytes(payload)
    return path


@dataclass(frozen=True)
class _Building:
    """What the table must hold for one building; ``present`` and ``conflicting`` name fields."""

    bedrooms: float = 0.0
    full_baths: float = 0.0
    half_baths: float = 0.0
    stories: float = 0.0
    present: frozenset[str] = frozenset()
    conflicting: frozenset[str] = frozenset()
    bedroom_count: int = 0
    bathroom_count: float = 0.0


_BEDROOMS = frozenset({"bedrooms"})
_FULL_BATHS = frozenset({"full_baths"})
_HALF_BATHS = frozenset({"half_baths"})
_NO_BUILDINGS = {
    "total_buildings": 0,
    "with_bedrooms": 0,
    "with_bathrooms": 0,
    "with_both": 0,
    "with_stories": 0,
}


def _text(counts: Mapping[str, float]) -> dict[str, str]:
    """Counts as text, which shows the sign of a zero: ``-0.0 == 0.0``."""
    return {field: repr(value) for field, value in counts.items()}


def _assert_table(
    test: SimpleTestCase,
    table: FixturesAggregator | PythonFixturesOracle,
    *,
    records: int,
    used: int,
    buildings: Mapping[tuple[str, int], _Building],
    stats: dict[str, int],
) -> None:
    test.assertEqual(table.total_fixture_records, records)
    test.assertEqual(table.records_used, used)
    test.assertEqual(table.get_stats(), stats)
    test.assertEqual(
        table.fixture_fields, {key: building.present for key, building in buildings.items()}
    )
    test.assertEqual(
        table.conflicting_fields,
        {key: building.conflicting for key, building in buildings.items() if building.conflicting},
    )
    test.assertEqual(table.fixtures_cache.keys(), buildings.keys())
    for key, building in {**buildings, ("MISSING", 99): _Building()}.items():
        with test.subTest(building=key):
            counts = {
                "bedrooms": building.bedrooms,
                "full_baths": building.full_baths,
                "half_baths": building.half_baths,
                "stories": building.stories,
            }
            test.assertEqual(_text(table.get_fixtures(*key)), _text(counts))
            if key in buildings:
                test.assertEqual(_text(table.fixtures_cache[key]), _text(counts))
            test.assertEqual(table.get_bedroom_count(*key), building.bedroom_count)
            test.assertEqual(repr(table.get_bathroom_count(*key)), repr(building.bathroom_count))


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


class FixturesTableTests(SimpleTestCase):
    def _assert_file(
        self,
        payload: bytes,
        *,
        records: int,
        used: int,
        buildings: Mapping[tuple[str, int], _Building],
        stats: dict[str, int],
    ) -> FixturesAggregator:
        """Rust and the Python oracle both read the expected table from ``payload``."""
        actual = FixturesAggregator()
        oracle = PythonFixturesOracle()
        with TemporaryDirectory() as directory:
            path = _write_bytes(directory, payload)
            actual.load_fixtures_file(path)
            oracle.load_fixtures_file(path)
        for table in (actual, oracle):
            with self.subTest(table=type(table).__name__):
                _assert_table(
                    self, table, records=records, used=used, buildings=buildings, stats=stats
                )
        return actual

    def test_non_ascii_latin1_and_special_whitespace(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b"\xa0CAF\xc9\x85\t1\tRMB\tCaf\xe9\t3.00\n"
            b"\x1cP2\x1f\t\xa02\x1d\t\x85RMF\x1e\tBath\t 2.00 \n"
            b"P3\t1\tRMB\tInvalid\xff\t1.00\n"
            b"\t1\tRMB\tEmpty acct\t2.00\n"
        )
        self._assert_file(
            payload,
            records=4,
            used=4,
            buildings={
                ("CAFÉ", 1): _Building(bedrooms=3.0, present=_BEDROOMS, bedroom_count=3),
                ("P2", 2): _Building(full_baths=2.0, present=_FULL_BATHS, bathroom_count=2.0),
                ("P3", 1): _Building(bedrooms=1.0, present=_BEDROOMS, bedroom_count=1),
                ("", 1): _Building(bedrooms=2.0, present=_BEDROOMS, bedroom_count=2),
            },
            stats={
                "total_buildings": 4,
                "with_bedrooms": 3,
                "with_full_baths": 1,
                "with_half_baths": 0,
                "with_bathrooms": 1,
                "with_both": 0,
                "with_stories": 0,
            },
        )

    def test_line_endings_blank_lines_and_missing_trailing_newline(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\r\n"
            b"P1\t1\tRMB\tA\t2.00\r\n"
            b"\r\n"
            b"P2\t1\tRMF\tB\t1.00\r"
            b"P3\t1\tRMH\tC\t1.00\n"
            b"P4\t1\tRMB\tD\t4.00"
        )
        self._assert_file(
            payload,
            records=5,
            used=4,
            buildings={
                ("P1", 1): _Building(bedrooms=2.0, present=_BEDROOMS, bedroom_count=2),
                ("P2", 1): _Building(full_baths=1.0, present=_FULL_BATHS, bathroom_count=1.0),
                ("P3", 1): _Building(half_baths=1.0, present=_HALF_BATHS, bathroom_count=0.5),
                ("P4", 1): _Building(bedrooms=4.0, present=_BEDROOMS, bedroom_count=4),
            },
            stats={
                "total_buildings": 4,
                "with_bedrooms": 2,
                "with_full_baths": 1,
                "with_half_baths": 1,
                "with_bathrooms": 2,
                "with_both": 0,
                "with_stories": 0,
            },
        )

    def test_quotes_are_literal_under_quote_none(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b'P1\t1\tRMB\t"unclosed quote\t3.00\n'
            b'"P2"\t1\tRMF\tdesc\t"2.00"\n'
            b"P3\t1\tRMB\tdesc\t2.00\n"
            b"P4\t1\tRMH\t'single'\t1.00\n"
        )
        # The units of "P2" are the text "2.00" with its quotes, which is not a number.
        self._assert_file(
            payload,
            records=4,
            used=3,
            buildings={
                ("P1", 1): _Building(bedrooms=3.0, present=_BEDROOMS, bedroom_count=3),
                ("P3", 1): _Building(bedrooms=2.0, present=_BEDROOMS, bedroom_count=2),
                ("P4", 1): _Building(half_baths=1.0, present=_HALF_BATHS, bathroom_count=0.5),
            },
            stats={
                "total_buildings": 3,
                "with_bedrooms": 2,
                "with_full_baths": 0,
                "with_half_baths": 1,
                "with_bathrooms": 1,
                "with_both": 0,
                "with_stories": 0,
            },
        )

    def test_numeric_edge_cases_and_non_finite_values(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b"Z1\t1\tRMB\tzero\t0.00\n"
            b"Z2\t1\tRMB\tzero-negzero\t0.00\n"
            b"Z2\t1\tRMB\tzero-negzero\t-0.00\n"
            b"NEG\t1\tRMB\tneg\t-1.00\n"
            b"SCI1\t1\tRMB\tsci\t1e1\n"
            b"SCI2\t1\tRMF\tsci\t2.5E-1\n"
            b"UND\t1_0\tRMB\tunder\t1_0.5\n"
            b"DOT1\t+1\tRMB\tdot\t.5\n"
            b"DOT2\t1\tRMB\tdot\t2.\n"
            b"PLUS\t1\tRMF\tplus\t+3.0\n"
            b"BAD1\t1\tRMB\tnan\tNaN\n"
            b"BAD2\t1\tRMB\tnan\tnan\n"
            b"BAD3\t1\tRMB\tinf\tinf\n"
            b"BAD4\t1\tRMB\tinf\t-inf\n"
            b"BAD5\t1\tRMB\tinf\tInfinity\n"
            b"BAD6\t1\tRMB\tinf\t-INFINITY\n"
            b"BAD7\t1.0\tRMB\tfloat_bnum\t2.0\n"
            b"BAD8\tabc\tRMB\talpha_bnum\t2.0\n"
            b"BAD9\t\xb2\tRMB\tsup_bnum\t2.0\n"
            b"BAD10\t1__0\tRMB\tdouble_under\t2.0\n"
            b"BAD11\t_1\tRMB\tleading_under\t2.0\n"
            b"BAD12\t1_\tRMB\ttrailing_under\t2.0\n"
            b"BAD13\t1\tRMB\tbad_under\t1_.0\n"
            b"BAD14\t1\tRMB\tbad_under\t1._0\n"
            b"BAD15\t1\tRMB\tbad_under\t1_e2\n"
            b"BAD16\t1\tRMB\tbad_under\t1e_2\n"
            b"BAD17\t1\tRMB\tbad_under\t1__0.0\n"
            b"NONROOM\tbad\tXYZ\tother\tnot_a_float\n"
        )
        self._assert_file(
            payload,
            records=28,
            used=10,
            buildings={
                ("Z1", 1): _Building(bedrooms=0.0, present=_BEDROOMS, bedroom_count=0),
                ("Z2", 1): _Building(bedrooms=-0.0, present=_BEDROOMS, bedroom_count=0),
                ("NEG", 1): _Building(bedrooms=-1.0, present=_BEDROOMS, bedroom_count=-1),
                ("SCI1", 1): _Building(bedrooms=10.0, present=_BEDROOMS, bedroom_count=10),
                ("SCI2", 1): _Building(full_baths=0.25, present=_FULL_BATHS, bathroom_count=0.25),
                ("UND", 10): _Building(bedrooms=10.5, present=_BEDROOMS, bedroom_count=10),
                ("DOT1", 1): _Building(bedrooms=0.5, present=_BEDROOMS, bedroom_count=0),
                ("DOT2", 1): _Building(bedrooms=2.0, present=_BEDROOMS, bedroom_count=2),
                ("PLUS", 1): _Building(full_baths=3.0, present=_FULL_BATHS, bathroom_count=3.0),
            },
            stats={
                "total_buildings": 9,
                "with_bedrooms": 4,
                "with_full_baths": 2,
                "with_half_baths": 0,
                "with_bathrooms": 2,
                "with_both": 0,
                "with_stories": 0,
            },
        )

    def test_header_variants_and_missing_required_columns(self) -> None:
        # Reordered, mixed-case, whitespace-padded, duplicate normalized header (last wins)
        payload = (
            b" UNITS \tacct\tTYPE\tbld_num\tUnits\n"
            b"9.00\tP1\tRMB\t1\t3.00\n"
            b"8.00\tP1\tRMF\t1\t2.00\n"
            b"7.00\tP1\tRMH\t1\t1.00\n"
        )
        self._assert_file(
            payload,
            records=3,
            used=3,
            buildings={
                ("P1", 1): _Building(
                    bedrooms=3.0,
                    full_baths=2.0,
                    half_baths=1.0,
                    present=_BEDROOMS | _FULL_BATHS | _HALF_BATHS,
                    bedroom_count=3,
                    bathroom_count=2.5,
                ),
            },
            stats={
                "total_buildings": 1,
                "with_bedrooms": 1,
                "with_full_baths": 1,
                "with_half_baths": 1,
                "with_bathrooms": 1,
                "with_both": 1,
                "with_stories": 0,
            },
        )

        for missing_header in (
            b"",
            b"bld_num\ttype\tunits\n1\tRMB\t3.0\n",
            b"acct\ttype\tunits\nP1\tRMB\t3.0\n",
            b"acct\tbld_num\tunits\nP1\t1\t3.0\n",
            b"acct\tbld_num\ttype\nP1\t1\tRMB\n",
        ):
            with self.subTest(header=missing_header):
                self._assert_file(
                    missing_header, records=0, used=0, buildings={}, stats=_NO_BUILDINGS
                )

    def test_wrong_column_counts_and_conflicts_including_all_conflicting_building(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b"C1\t1\tRMB\tdesc\t3.00\n"
            b"C1\t1\tRMB\tdesc\t1.00\n"
            b"C1\t1\tRMB\tdesc\t3.00\n"
            b"C2\t1\tRMB\tdesc\t2.00\n"
            b"C2\t1\tRMB\tdesc\t4.00\n"
            b"C2\t1\tRMB\tdesc\t4.00\n"
            b"C3\t1\tRMF\tdesc\t2.00\n"
            b"C3\t1\tRMH\tdesc\t1.00\n"
            b"C3\t1\tRMF\tdesc\t3.00\n"
            b"SHORT\t1\tRMB\tdesc\n"
            b"LONG\t1\tRMB\tdesc\t2.00\textra\n"
        )
        actual = self._assert_file(
            payload,
            records=11,
            used=9,
            buildings={
                ("C1", 1): _Building(conflicting=_BEDROOMS),
                ("C2", 1): _Building(conflicting=_BEDROOMS),
                ("C3", 1): _Building(half_baths=1.0, present=_HALF_BATHS, conflicting=_FULL_BATHS),
            },
            stats={
                "total_buildings": 3,
                "with_bedrooms": 0,
                "with_full_baths": 0,
                "with_half_baths": 1,
                "with_bathrooms": 1,
                "with_both": 0,
                "with_stories": 0,
            },
        )
        self.assertEqual(actual.conflict_building_count, 3)
        self.assertEqual(actual.conflict_field_count, 3)
        self.assertEqual(actual.building_count, 3)

    def test_missing_file_warning_contract_and_rust_raises(self) -> None:
        with TemporaryDirectory() as directory:
            missing = Path(directory) / "does_not_exist.txt"
            with self.assertRaises(FileNotFoundError):
                hcad_fast.load_fixtures_file(str(missing))

            aggregator = FixturesAggregator()
            oracle = PythonFixturesOracle()
            with self.assertLogs(
                "counties.harris.etl_pipeline.fixtures_aggregator", level="WARNING"
            ):
                aggregator.load_fixtures_file(missing)
            oracle.load_fixtures_file(missing)
            for table in (aggregator, oracle):
                _assert_table(self, table, records=0, used=0, buildings={}, stats=_NO_BUILDINGS)

    def test_a_missing_file_of_conditions_is_the_one_that_the_warning_names(self) -> None:
        with TemporaryDirectory() as directory:
            fixtures = Path(directory) / "fixtures.txt"
            fixtures.write_text("acct\tbld_num\ttype\tunits\n1\t1\tRMB\t3\n")
            missing = Path(directory) / "structural_elem1.txt"
            with self.assertLogs(
                "counties.harris.etl_pipeline.fixtures_aggregator", level="WARNING"
            ) as logs:
                FixturesAggregator().load_fixtures_file(fixtures, missing)

        self.assertIn(str(missing), logs.output[0])
        self.assertNotIn("Fixtures file not found", logs.output[0])

    def test_clear_cache_and_reload_reset_state(self) -> None:
        aggregator = FixturesAggregator()
        with TemporaryDirectory() as directory:
            first = _write_fixtures(directory, "P1\t1\tRMB\tA\t3.00\n")
            aggregator.load_fixtures_file(first)
            self.assertEqual(aggregator.get_bedroom_count("P1", 1), 3)
            self.assertEqual(aggregator.building_count, 1)

            aggregator.clear_cache()
            self.assertEqual(aggregator.get_bedroom_count("P1", 1), 0)
            self.assertEqual(aggregator.building_count, 0)
            self.assertEqual(aggregator.fixtures_cache, {})
            self.assertEqual(aggregator.fixture_fields, {})
            self.assertEqual(aggregator.conflicting_fields, {})
            self.assertEqual(aggregator.get_stats()["total_buildings"], 0)

            second = _write_fixtures(directory, "P2\t2\tRMF\tB\t2.00\n")
            aggregator.load_fixtures_file(second)
            self.assertEqual(aggregator.get_bedroom_count("P1", 1), 0)
            self.assertEqual(aggregator.get_bathroom_count("P2", 2), 2.0)
            self.assertEqual(aggregator.total_fixture_records, 1)
            self.assertEqual(aggregator.records_used, 1)
