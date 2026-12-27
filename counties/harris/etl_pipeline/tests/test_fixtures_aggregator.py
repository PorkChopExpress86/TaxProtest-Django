"""Room counts from fixtures.txt and Rust/Python parity tests."""

from __future__ import annotations

import math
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


def _assert_parity(
    test: SimpleTestCase,
    actual: FixturesAggregator,
    oracle: PythonFixturesOracle,
    extra_keys: list[tuple[str, int]] | None = None,
) -> None:
    test.assertEqual(actual.total_fixture_records, oracle.total_fixture_records)
    test.assertEqual(actual.records_used, oracle.records_used)
    test.assertEqual(actual.fixtures_cache, oracle.fixtures_cache)
    test.assertEqual(actual.fixture_fields, oracle.fixture_fields)
    test.assertEqual(actual.conflicting_fields, oracle.conflicting_fields)
    test.assertEqual(actual.get_stats(), oracle.get_stats())

    keys = list(oracle.fixtures_cache.keys()) + (extra_keys or []) + [("MISSING", 99)]
    for acct, bnum in keys:
        test.assertEqual(
            actual.get_bedroom_count(acct, bnum),
            oracle.get_bedroom_count(acct, bnum),
            msg=f"bedroom mismatch for {(acct, bnum)!r}",
        )
        test.assertEqual(
            actual.get_bathroom_count(acct, bnum),
            oracle.get_bathroom_count(acct, bnum),
            msg=f"bathroom mismatch for {(acct, bnum)!r}",
        )
        actual_fx = actual.get_fixtures(acct, bnum)
        oracle_fx = oracle.get_fixtures(acct, bnum)
        test.assertEqual(actual_fx, oracle_fx, msg=f"fixtures mismatch for {(acct, bnum)!r}")
        for field in ("bedrooms", "full_baths", "half_baths", "stories"):
            test.assertEqual(
                math.copysign(1.0, actual_fx[field]),
                math.copysign(1.0, oracle_fx[field]),
                msg=f"sign mismatch for {(acct, bnum)!r}.{field}",
            )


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


class RustFixturesParityTests(SimpleTestCase):
    def _assert_bytes_parity(
        self, payload: bytes, extra_keys: list[tuple[str, int]] | None = None
    ) -> FixturesAggregator:
        actual = FixturesAggregator()
        oracle = PythonFixturesOracle()
        with TemporaryDirectory() as directory:
            path = _write_bytes(directory, payload)
            actual.load_fixtures_file(path)
            oracle.load_fixtures_file(path)
        _assert_parity(self, actual, oracle, extra_keys=extra_keys)
        return actual

    def test_non_ascii_latin1_and_special_whitespace(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b"\xa0CAF\xc9\x85\t1\tRMB\tCaf\xe9\t3.00\n"
            b"\x1cP2\x1f\t\xa02\x1d\t\x85RMF\x1e\tBath\t 2.00 \n"
            b"P3\t1\tRMB\tInvalid\xff\t1.00\n"
            b"\t1\tRMB\tEmpty acct\t2.00\n"
        )
        actual = self._assert_bytes_parity(payload, extra_keys=[("CAFÉ", 1), ("", 1)])
        self.assertEqual(actual.get_bedroom_count("CAFÉ", 1), 3)
        self.assertEqual(actual.get_bathroom_count("P2", 2), 2.0)
        self.assertEqual(actual.get_bedroom_count("P3", 1), 1)
        self.assertEqual(actual.get_bedroom_count("", 1), 2)

    def test_line_endings_blank_lines_and_missing_trailing_newline(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\r\n"
            b"P1\t1\tRMB\tA\t2.00\r\n"
            b"\r\n"
            b"P2\t1\tRMF\tB\t1.00\r"
            b"P3\t1\tRMH\tC\t1.00\n"
            b"P4\t1\tRMB\tD\t4.00"
        )
        actual = self._assert_bytes_parity(payload)
        self.assertEqual(actual.total_fixture_records, 5)
        self.assertEqual(actual.records_used, 4)

    def test_quotes_are_literal_under_quote_none(self) -> None:
        payload = (
            b"acct\tbld_num\ttype\ttype_dscr\tunits\n"
            b'P1\t1\tRMB\t"unclosed quote\t3.00\n'
            b'"P2"\t1\tRMF\tdesc\t"2.00"\n'
            b"P3\t1\tRMB\tdesc\t2.00\n"
            b"P4\t1\tRMH\t'single'\t1.00\n"
        )
        actual = self._assert_bytes_parity(payload)
        self.assertEqual(actual.get_bedroom_count("P1", 1), 3)
        self.assertEqual(actual.get_bathroom_count('"P2"', 1), 0.0)
        self.assertEqual(actual.get_bedroom_count("P3", 1), 2)
        self.assertEqual(actual.get_bathroom_count("P4", 1), 0.5)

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
        self._assert_bytes_parity(payload)

    def test_header_variants_and_missing_required_columns(self) -> None:
        # Reordered, mixed-case, whitespace-padded, duplicate normalized header (last wins)
        payload = (
            b" UNITS \tacct\tTYPE\tbld_num\tUnits\n"
            b"9.00\tP1\tRMB\t1\t3.00\n"
            b"8.00\tP1\tRMF\t1\t2.00\n"
            b"7.00\tP1\tRMH\t1\t1.00\n"
        )
        actual = self._assert_bytes_parity(payload)
        self.assertEqual(actual.get_bedroom_count("P1", 1), 3)
        self.assertEqual(actual.get_bathroom_count("P1", 1), 2.5)

        for missing_header in (
            b"",
            b"bld_num\ttype\tunits\n1\tRMB\t3.0\n",
            b"acct\ttype\tunits\nP1\tRMB\t3.0\n",
            b"acct\tbld_num\tunits\nP1\t1\t3.0\n",
            b"acct\tbld_num\ttype\nP1\t1\tRMB\n",
        ):
            with self.subTest(header=missing_header):
                actual = self._assert_bytes_parity(missing_header)
                self.assertEqual(actual.total_fixture_records, 0)
                self.assertEqual(actual.records_used, 0)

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
        actual = self._assert_bytes_parity(payload)
        self.assertEqual(actual.fixture_fields[("C1", 1)], frozenset())
        self.assertEqual(actual.conflicting_fields[("C1", 1)], frozenset({"bedrooms"}))
        self.assertEqual(actual.conflicting_fields[("C2", 1)], frozenset({"bedrooms"}))
        self.assertEqual(actual.get_bathroom_count("C3", 1), 0.0)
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
            _assert_parity(self, aggregator, oracle)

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
