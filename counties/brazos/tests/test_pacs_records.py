"""Tests for reading whole records from a certified PACS file, split ones included (#314)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from counties.brazos.parsers.pacs import iter_pacs_records

LENGTH = 40


def _record(number: int) -> str:
    return f"{number:012d}".ljust(LENGTH, ".")


def _split(record: str, *breaks: tuple[int, str]) -> str:
    """Put line breaks into a record in place of the characters that were there."""
    for position, line_break in breaks:
        record = record[:position] + line_break + record[position + len(line_break) :]
    return record


class IterPacsRecordsTests(SimpleTestCase):
    def _read(self, *records: str, end: str = "\r\n") -> list[tuple[int, str, bool]]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "APPRAISAL_INFO.TXT"
            path.write_bytes("".join(record + end for record in records).encode("latin-1"))
            return [
                (record.line_number, record.text, record.is_whole)
                for record in iter_pacs_records(path)
            ]

    def test_a_record_split_over_several_lines_is_read_as_one(self):
        """Its line breaks count toward the length, so later fields keep their positions."""
        first, last = _record(1), _record(3)
        cases = {
            "two breaks, as in the 2024 export": ((15, "\n"), (30, "\n")),
            "a carriage return and line feed": ((15, "\r\n"),),
            "breaks next to each other": ((15, "\n"), (16, "\n")),
            "a break at the end of the record": ((LENGTH - 1, "\n"),),
        }
        for name, breaks in cases.items():
            with self.subTest(name):
                split = _split(_record(2), *breaks)

                self.assertEqual(
                    self._read(first, split, last),
                    [
                        (1, first, True),
                        (2, split, True),
                        (3 + len(breaks), last, True),
                    ],
                )

    def test_split_records_that_open_the_file_or_follow_each_other_are_read(self):
        splits = [_split(_record(number), (20, "\n")) for number in (1, 2)]
        whole = [_record(number) for number in (3, 4, 5)]

        self.assertEqual(
            self._read(*splits, *whole),
            [
                (number, record, True)
                for number, record in zip((1, 3, 5, 6, 7), splits + whole, strict=True)
            ],
        )

    def test_pieces_that_do_not_add_up_are_not_joined(self):
        first, last = _record(1), _record(3)
        cases = {
            "one character short": ("2".ljust(15, "."), "x" * (LENGTH - 18)),
            "one character over": ("2".ljust(15, "."), "x" * (LENGTH - 16)),
        }
        for name, (start, rest) in cases.items():
            with self.subTest(name):
                self.assertEqual(
                    self._read(first, start, rest, last),
                    [(1, first, True), (2, start, False), (3, rest, False), (4, last, True)],
                )

    def test_a_short_last_line_and_an_over_long_line_are_not_whole(self):
        first, second = _record(1), _record(2)

        self.assertEqual(
            self._read(first, second + "x", second, second[:30]),
            [
                (1, first, True),
                (2, second + "x", False),
                (3, second, True),
                (4, second[:30], False),
            ],
        )

    def test_blank_lines_between_records_are_skipped_but_counted(self):
        first, second = _record(1), _record(2)

        for end in ("\r\n", "\n"):
            with self.subTest(end=end):
                self.assertEqual(
                    self._read(first, "", "   ", second, "", end=end),
                    [(1, first, True), (4, second, True)],
                )

    def test_a_file_without_records_yields_nothing(self):
        self.assertEqual(self._read(), [])
        self.assertEqual(self._read("", "  "), [])
