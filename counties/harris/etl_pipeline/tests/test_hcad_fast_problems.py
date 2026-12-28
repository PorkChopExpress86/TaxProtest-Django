"""Per-file cell problems reported by ``hcad_fast.validate_dataset`` (#230)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import hcad_fast
from django.test import SimpleTestCase


class ValidateDatasetProblemsTests(SimpleTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, text: str) -> str:
        path = self.root / name
        path.write_text(text, encoding="latin-1")
        return str(path)

    def test_property_file_reports_counts_and_first_problems(self) -> None:
        path = self._write(
            "real_acct.txt",
            "acct\tstate_class\ttot_appr_val\n"
            "P1\tA1\t$250,000\n"
            "123456789012345678901\tA1\t1\n"
            "P3\tA1\tnan\n"
            "C1\tF1\t1\n",
        )

        summary = hcad_fast.validate_dataset("real_acct", [path])

        (file,) = summary.files
        self.assertEqual(file.path, path)
        self.assertEqual(
            (file.records, file.loaded, file.invalid, file.skipped),
            (4, 3, 0, 1),
        )
        self.assertEqual(
            file.problems,
            [
                (3, "account_number", "account_number does not fit the column"),
                (4, "value", "invalid numeric value"),
            ],
        )
        self.assertEqual(
            file.problem_counts,
            {"account_number does not fit the column": 1, "invalid numeric value": 1},
        )
        # Totals are unchanged by problem reporting.
        self.assertEqual((summary.loaded, summary.invalid, summary.skipped), (3, 0, 1))

    def test_building_files_report_problems_per_file(self) -> None:
        first = self._write("building_res.txt", "acct\tbld_num\theat_ar\nP1\t1\t2\nP1\t0\t1e8\n")
        second = self._write("building_res_2.txt", "acct\tbld_num \theat_ar\nP1\t2\t1\n")

        summary = hcad_fast.validate_dataset(
            "building_res",
            [first, second],
            account_map={"P1": 1},
            fixtures=[hcad_fast.FixturesTable.empty(), hcad_fast.FixturesTable.empty()],
        )

        self.assertEqual([file.path for file in summary.files], [first, second])
        self.assertEqual(
            summary.files[0].problems,
            [
                (3, "building_number", "building_number out of range"),
                (3, "heat_area", "heat_area does not fit the column"),
            ],
        )
        self.assertEqual(
            summary.files[1].problems[0],
            (1, "building_number", "invalid layout; missing building_number"),
        )

    def test_fixtures_table_reports_ignored_room_rows(self) -> None:
        path = self._write(
            "fixtures.txt",
            "acct\tbld_num\ttype\tunits\nP1\t1\tRMB\t$2\nP1\t1.0\tRMF\t1\nP1\t1\tRMH\t1\n",
        )

        table = hcad_fast.load_fixtures_file(path)

        self.assertEqual(
            table.problems,
            [(2, "units", "invalid numeric units"), (3, "bld_num", "invalid numeric bld_num")],
        )
        self.assertEqual(
            table.problem_counts,
            {"invalid numeric units": 1, "invalid numeric bld_num": 1},
        )
        self.assertEqual(
            (table.total_fixture_records, table.records_used, table.invalid, table.skipped),
            (3, 1, 2, 0),
        )

    def test_fixtures_table_reports_story_heights_it_cannot_store(self) -> None:
        path = self._write(
            "fixtures.txt",
            "acct\tbld_num\ttype\tunits\n" "P1\t1\tSTY\t100\nP2\t1\tSTY\t1,5\nP3\t1\tSTY\t1.5\n",
        )

        table = hcad_fast.load_fixtures_file(path)

        self.assertEqual(
            table.problems,
            [
                (2, "units", "units does not fit the column"),
                (3, "units", "invalid numeric units"),
            ],
        )
        self.assertEqual(table.get_fixtures("P3", 1)["stories"], 1.5)

    def test_fixtures_table_counts_shifted_rows_and_blank_lines(self) -> None:
        header = "acct\tbld_num\ttype\tunits\n"
        good, shifted = "P1\t1\tRMB\t3\n", "P1\t\t1\tRMF\t2\n"
        for text, shape, stored in (
            # (misaligned, blank), (total_fixture_records, records_used, invalid, skipped)
            (header + good + shifted + "\n" + "   \n", (1, 2), (4, 1, 2, 1)),
            # As wide as the header, but without a value.
            (header + "\t\t\t\n", (0, 1), (1, 0, 0, 1)),
            (header, (0, 0), (0, 0, 0, 0)),
            # The rows of a file without the columns are not counted.
            ("acct\tbld_num\ttype\n" + good, (0, 0), (0, 0, 0, 0)),
        ):
            with self.subTest(text):
                table = hcad_fast.load_fixtures_file(self._write("fixtures.txt", text))

                self.assertEqual((table.misaligned, table.blank), shape)
                self.assertEqual(
                    (table.total_fixture_records, table.records_used, table.invalid, table.skipped),
                    stored,
                )

    def test_expected_year_and_row_shape_counters(self) -> None:
        path = self._write(
            "real_acct.txt",
            "acct\tstate_class\tyr\n"
            "P1\tA1\t2026\n"
            "P2\tF1\t2025\n"
            "P3\tA1\t\n"
            "P4\t\tA1\t2026\n"
            "\t\t\n",
        )

        summary = hcad_fast.validate_dataset("real_acct", [path], expected_year=2026)

        (file,) = summary.files
        self.assertEqual((file.records, file.misaligned, file.blank), (5, 1, 1))
        self.assertEqual(file.observed_source_years, [2025, 2026])
        self.assertEqual(
            file.problems,
            [
                (3, "source_year", "source year 2025 differs from requested 2026"),
                (4, "source_year", "invalid source year"),
            ],
        )
