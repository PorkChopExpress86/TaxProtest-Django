"""What ``hcad_fast.PacsReader`` gives for the odd records of a fixed-width PACS file."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import hcad_fast
from django.test import SimpleTestCase

#: A name, a text, two whole numbers and two amounts.
FIELDS = (
    ("home", 0, 4, "text"),
    ("note", 4, 14, "text"),
    ("year", 14, 18, "whole"),
    ("seq", 18, 24, "whole_or_zero"),
    ("amount", 24, 36, "decimal"),
    ("acres", 36, 48, "decimal"),
)
LENGTH = 50
ACRES = {"acres": 4}
NAMES = tuple(name for name, *_ in FIELDS)


def record(
    home: str = "H1", note: str = "", year: str = "", seq: str = "", amount: str = "", acres=""
) -> str:
    values = zip(FIELDS, (home, note, year, seq, amount, acres), strict=True)
    return "".join(value.ljust(end - start) for (_, start, end, _), value in values).ljust(LENGTH)


class PacsReaderTestCase(SimpleTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "FILE.TXT"

    def read(self, text: str, **rules) -> tuple[hcad_fast.PacsReader, list, str, list]:
        """The reader, then the rows, the COPY text and the problems of all batches together."""
        self.path.write_bytes(text.encode("latin-1"))
        rules.setdefault("rows", NAMES)
        reader = hcad_fast.PacsReader(self.path, FIELDS, implied_places=ACRES, **rules)
        rows, copied, problems = [], b"", []
        for batch in reader:
            rows += batch.rows
            copied += batch.copy_text
            problems += [
                (found.record, found.line, found.kind, found.field, found.value)
                for found in batch.problems
            ]
        return reader, rows, copied.decode(), problems

    def read_lines(self, *lines: str, **rules) -> tuple[hcad_fast.PacsReader, list, str, list]:
        return self.read("".join(line + "\r\n" for line in lines), **rules)


class RecordTests(PacsReaderTestCase):
    def assert_records(self, text: str, expected: list[tuple[int, str]], *problems) -> None:
        """Each record's number and note, and the problems."""
        _, rows, _, found = self.read(text, rows=("note",))
        self.assertEqual(rows, expected)
        self.assertEqual(found, list(problems))

    def test_a_line_ends_with_cr_lf_or_both(self) -> None:
        first, second = record("A", "ONE"), record("B", "TWO")
        for end in ("\r\n", "\n", "\r"):
            for last in (end, ""):
                with self.subTest(end=end, last=last):
                    self.assert_records(first + end + second + last, [(1, "ONE"), (2, "TWO")])
        self.assert_records(f"{first}\r{second}\n", [(1, "ONE"), (2, "TWO")])

    def test_a_record_that_line_breaks_split_is_joined(self) -> None:
        """They count toward its length, so later fields keep their positions."""
        last = record("B", "TWO", amount="7")
        for name, note, read in (
            ("LF", "ON\nE", "ON E"),
            ("CR", "ON\rE", "ON E"),
            ("CRLF", "ON\r\nE", "ON E"),
            ("two beside each other", "ON\n\nE", "ON E"),
            ("two apart", "O\nN\rE", "O N E"),
        ):
            with self.subTest(name):
                split = record("A", note, amount="5")

                _, rows, _, problems = self.read(
                    f"{split}\r\n{last}\r\n{last[:-1]}x\r\n", rows=("note", "amount")
                )

                self.assertEqual(rows, [(1, read, Decimal(5)), (2, "TWO", Decimal(7))])
                self.assertEqual(problems, [])

    def test_pieces_that_do_not_add_up_are_records_of_their_own(self) -> None:
        whole = record("A", "ONE")
        for name, rest in (("too short", "x" * 29), ("too long", "x" * 31)):
            with self.subTest(name):
                _, rows, _, problems = self.read_lines(whole, "B".ljust(18), rest, whole)

                self.assertEqual([row[0] for row in rows], [1, 2, 3])  # The fourth is a copy.
                self.assertEqual(
                    [found for found in problems if found[2] == "length"],
                    [
                        (2, 2, "length", None, 18),
                        (3, 3, "length", None, len(rest)),
                    ],
                )

    def test_a_record_that_the_end_of_the_file_cuts_off(self) -> None:
        _, rows, _, problems = self.read(f"{record('A')}\r\n{record('B', 'TWO')[:20]}")

        self.assertEqual(rows[1], (2, "B", "TWO", None, 0, None, None))
        self.assertEqual(problems, [(2, 2, "length", None, 20), (2, 2, "short", None, 20)])

    def test_a_record_is_short_when_it_ends_before_a_field_does(self) -> None:
        """Wherever that field is in the layout."""
        fields = [("last", 5, 10, "text"), ("first", 0, 5, "text")]
        for length, kinds in ((10, []), (9, ["short"]), (5, ["short"])):
            with self.subTest(length=length):
                self.path.write_bytes(b"x" * length)
                (batch,) = hcad_fast.PacsReader(self.path, fields)
                self.assertEqual([found.kind for found in batch.problems], kinds)

    def test_blank_lines_count_for_the_line_and_not_for_the_record(self) -> None:
        _, _, _, problems = self.read(f"\r\n \xa0\x85\x1c\n{record()}\n\r{record(amount='BAD')}")

        self.assertEqual(problems, [(2, 5, "malformed", "amount", None)])

    def test_the_line_of_a_split_record_is_its_first(self) -> None:
        split = record("A", "O\nN\nE", amount="BAD")

        _, _, _, problems = self.read_lines(record(), split, record("B", amount="BAD"))

        self.assertEqual(
            problems,
            [(2, 2, "malformed", "amount", None), (3, 5, "malformed", "amount", None)],
        )

    def test_a_record_over_the_end_of_a_block_is_whole(self) -> None:
        """Each start moves the records, their breaks and their line ends over the end of the
        first block, which has 1 MiB."""
        whole, split = record(note="ONE"), record(note="TWO\r\nTHREE")
        count = 2**20 // (LENGTH + 2) + 100
        text = "\r\n".join([whole] * 1000 + [split] * (count - 1000) + [record("B", amount="BAD")])
        for start in range(LENGTH + 2):
            with self.subTest(start=start):
                reader, rows, _, problems = self.read(
                    " " * start + "\n" + text, rows=("note",), key=("home", "note")
                )

                # The blank line, a line for each whole record and two for each split one.
                line = 1 + 1000 + 2 * (count - 1000) + 1
                self.assertEqual(problems, [(count + 1, line, "malformed", "amount", None)])
                self.assertEqual(rows, [(1, "ONE"), (1001, "TWO THREE"), (count + 1, "")])
                self.assertEqual((reader.records, reader.duplicates), (count + 1, count - 2))

    def test_the_length_of_the_records_is_the_commonest_of_the_first_lines(self) -> None:
        short, usual = "x" * LENGTH, "x" * (LENGTH + 1)
        for name, lines, expected in (
            ("the commonest", [short, usual, usual], LENGTH + 1),
            ("the longest of equals", [usual, short], LENGTH + 1),
            ("blank lines do not count", ["", "", "   ", "   ", "   ", short], LENGTH),
            ("the first thousand only", [short] * 501 + [usual] * 600, LENGTH),
            ("blank ones are among the thousand", [""] * 999 + [short] + [usual] * 9, LENGTH),
            ("a thousand blank lines show none", [""] * 1000 + [short] * 9, 0),
            ("no record", ["", "  "], 0),
            ("nothing", [], 0),
        ):
            with self.subTest(name):
                self.path.write_bytes("".join(line + "\n" for line in lines).encode())
                reader = hcad_fast.PacsReader(self.path, FIELDS)
                self.assertEqual(reader.record_length, expected)

    def test_after_a_thousand_blank_lines_no_record_has_the_right_length(self) -> None:
        """Its records are read all the same."""
        reader, rows, _, problems = self.read("\n" * 1000 + record("A", "ONE"), rows=("note",))

        self.assertEqual((reader.record_length, rows), (0, [(1, "ONE")]))
        self.assertEqual(problems, [(1, 1001, "length", None, LENGTH)])

    def test_a_file_without_a_record_gives_nothing(self) -> None:
        for text in ("", "\r\n  \n"):
            with self.subTest(text=text):
                reader, rows, copied, problems = self.read(text, copy=NAMES)
                self.assertEqual((rows, copied, problems, reader.records), ([], "", [], 0))

    def test_errors_of_the_file_are_those_of_python(self) -> None:
        missing = self.path.parent / "MISSING.TXT"
        with self.assertRaises(FileNotFoundError) as expected, missing.open():
            pass
        with self.assertRaises(FileNotFoundError) as raised:
            hcad_fast.PacsReader(missing, FIELDS)
        self.assertEqual(str(raised.exception), str(expected.exception))


class ValueTests(PacsReaderTestCase):
    def values(self, field: str, raws: list[str]) -> tuple[list, dict[int, list[str]]]:
        """What is read from each text of ``field``, and the problems of each record."""
        lines = [record(f"H{number}", **{field: raw}) for number, raw in enumerate(raws, 1)]
        _, rows, _, problems = self.read_lines(*lines, rows=(field,))
        found: dict[int, list[str]] = {}
        for number, _, kind, name, _ in problems:
            self.assertEqual(name, field)
            found.setdefault(number, []).append(kind)
        return [value for _, value in rows], found

    def assert_values(self, field: str, cases: dict[str, tuple[object, list[str]]]) -> None:
        values, problems = self.values(field, list(cases))
        for number, (raw, (expected, kinds)) in enumerate(cases.items(), 1):
            with self.subTest(raw=raw):
                # By its text, because 1.0 and 1.00 are equal and NaN is not.
                self.assertEqual(repr(values[number - 1]), repr(expected))
                self.assertEqual(problems.get(number, []), kinds)

    def test_text_has_no_spaces_around_it_and_single_ones_inside(self) -> None:
        cases = {
            "  A  B ": "A B",
            "A\t\x0b\x0c\x1c\x1d": "A",
            "A\x1e\x1f\x85\xa0B": "A B",
            # These are no spaces.
            "\x1b\x7f\x84\x86\xad": "\x1b\x7f\x84\x86\xad",
            "\xc9\xd1\xff": "\xc9\xd1\xff",
            "\xa0": "",
            "a\\N'\"\0": "a\\N'\"\0",
        }
        self.assert_values("note", {raw: (text, []) for raw, text in cases.items()})

    def test_exact_decimals(self) -> None:
        cases = {
            "1": "1",
            "0012.50": "12.50",
            "1.00": "1.00",
            ".5": "0.5",
            "5.": "5",
            "+7": "7",
            "-7": "-7",
            "-0": "-0",
            "0": "0",
            "000": "0",
            "0.00": "0.00",
            "1_000.50": "1000.50",
            "_1__0_": "10",
            "1E3": "1E+3",
            "1e-3": "0.001",
            "12.5E+1": "125",
            "1E-7": "1E-7",
            "125E-9": "1.25E-7",
            "0E5": "0E+5",
            "0E-7": "0E-7",
            "1_E_2": "1E+2",
            # Floating point changes both.
            "9007199254.1": "9007199254.1",
            "99999999.999": "99999999.999",
            "\xa012\x1c": "12",
        }
        self.assert_values("amount", {raw: (Decimal(text), []) for raw, text in cases.items()})

    def test_text_that_is_no_finite_number(self) -> None:
        special = {
            "NaN": "NaN",
            "-nan12": "-NaN12",
            "NaN007": "NaN7",
            "sNaN": "sNaN",
            "Infinity": "Infinity",
            "-inf": "-Infinity",
        }
        unreadable = ["BAD", "1,000", "1 000", "$5", ".", "E5", "1E", "1E+", "--1", "1.2.3", "+"]
        unreadable += ["_", "1\0", "\xb2", "0x1F", "infinit", "nanx", "1E1.5", "1\xa05"]
        self.assert_values(
            "amount",
            {raw: (Decimal(text), ["malformed"]) for raw, text in special.items()}
            | dict.fromkeys(unreadable, (None, ["malformed"]))
            | {"": (None, [])},
        )

    def test_implied_places_divide_exactly(self) -> None:
        cases = {
            "000005739000": "573.9",
            "1": "0.0001",
            "10000": "1",
            "50000": "5",
            "500000": "50",
            "10000.0": "1.0",
            "1.00": "0.0001",
            "-5": "-0.0005",
            "0": "0",
            "0.00": "0.00",
            "-0": "-0",
            "1E6": "1E+2",
            "0E5": "0E+5",
            "1_0000": "1",
            "999999999999": "99999999.9999",
            # Beyond what the context of the division holds.
            "9E1000002": "9E+999998",
            "9E1000004": "Infinity",
            "-9E9999999": "-Infinity",
            "5E-1000022": "5E-1000026",
            "15E-1000023": "2E-1000026",
            "25E-1000023": "2E-1000026",
            "1E-9999999": "0E-1000026",
            "0E-9999999": "0E-1000026",
            "0E9999999": "0E+999999",
        }
        self.assert_values("acres", {raw: (Decimal(text), []) for raw, text in cases.items()})
        self.assert_values(
            "acres",
            {
                "": (None, []),
                "BAD": (None, ["malformed"]),
                "sNaN5": (Decimal("NaN5"), ["malformed"]),
                "-inf": (Decimal("-Infinity"), ["malformed"]),
            },
        )

    def test_whole_numbers(self) -> None:
        both = ["malformed", "not_plain"]
        cases: dict[str, tuple[int | None, list[str]]] = {
            "": (None, []),
            "0000": (None, []),
            "2026": (2026, []),
            "0007": (7, []),
            "+7": (7, ["not_plain"]),
            "-7": (-7, ["not_plain"]),
            "-0": (0, ["not_plain"]),
            "1_99": (199, ["not_plain"]),
            "1__9": (None, ["not_plain"]),
            "7.0": (None, ["not_plain"]),
            "2E3": (None, ["not_plain"]),
            "1.5": (None, both),
            "5E-1": (None, both),
            "NaN": (None, both),
            "BAD": (None, both),
            "\xb2": (None, both),
            "1 2": (None, both),
        }
        self.assert_values("year", cases)
        self.assert_values(
            "seq", {raw: (number or 0, kinds) for raw, (number, kinds) in cases.items()}
        )

    def test_copy_text_has_the_columns_that_were_asked_for(self) -> None:
        constants = ("2026", None, "a\tb\\c\n")
        _, _, copied, _ = self.read_lines(
            record("A\\N", "\xc9  \\.", "0000", "", "1_0.50", "12E5"),
            record("B", "", "2026", "7", "", ""),
            record("C", "", "", "", "1E-6", "0.01"),
            record("D", "", "", "", "1E-7", ""),
            copy=("note", "home", "seq", "year", "amount", "acres"),
            constants=constants,
        )

        tail = "\t2026\t\\N\ta\\tb\\\\c\\n\n"
        self.assertEqual(
            copied,
            f"\xc9 \\\\.\tA\\\\N\t0\t\\N\t10.50\t1.2E+2{tail}"
            f"\tB\t7\t2026\t\\N\t\\N{tail}"
            f"\tC\t0\t\\N\t0.000001\t0.000001{tail}"
            f"\tD\t0\t\\N\t1E-7\t\\N{tail}",
        )


class RuleTests(PacsReaderTestCase):
    def test_copies_are_equal_in_every_field_as_it_is_written(self) -> None:
        for name, first, second, is_copy in (
            ("the same", {}, {}, True),
            ("spaces", {"note": "A B"}, {"note": " A  B"}, True),
            ("leading zeros", {"amount": "1"}, {"amount": "001"}, True),
            ("an underscore", {"amount": "10"}, {"amount": "1_0"}, True),
            ("a point that divides nothing", {"acres": "1.0"}, {"acres": "1.00"}, True),
            ("trailing zeros", {"amount": "1.0"}, {"amount": "1.00"}, False),
            ("an exponent", {"amount": "100"}, {"amount": "1E2"}, False),
            ("the sign of zero", {"amount": "0"}, {"amount": "-0"}, False),
            ("nothing and zero", {"amount": ""}, {"amount": "0"}, False),
            ("nothing and zero in a number that is never nothing", {"seq": ""}, {"seq": "0"}, True),
            ("an unreadable text", {"amount": "BAD"}, {"amount": ""}, True),
        ):
            with self.subTest(name):
                lines = (record(**first), record(**second))

                reader, rows, _, problems = self.read_lines(*lines, rows=("home",), key=("home",))

                self.assertEqual(reader.duplicates, int(is_copy))
                self.assertEqual([row[0] for row in rows], [1] if is_copy else [1, 2])
                conflicts = [found for found in problems if found[2] == "conflict"]
                self.assertEqual(conflicts, [] if is_copy else [(2, 2, "conflict", None, None)])

                # Without a key they are two rows, or one.
                reader, rows, _, problems = self.read_lines(*lines, rows=("home",))
                self.assertEqual((reader.duplicates, len(rows)), (int(is_copy), 2 - is_copy))
                self.assertNotIn("conflict", reader.problem_counts)

    def test_a_row_is_compared_with_the_first_of_its_key(self) -> None:
        lines = [record("A", amount=raw) for raw in ("1", "2", "2", "1")]

        reader, _, _, problems = self.read_lines(*lines, key=("home",))

        self.assertEqual(problems, [(2, 2, "conflict", None, None), (3, 3, "conflict", None, None)])
        self.assertEqual(reader.duplicates, 1)
        reader, rows, _, _ = self.read_lines(*lines)
        self.assertEqual((reader.duplicates, [row[0] for row in rows]), (2, [1, 2]))

    def test_the_parts_of_a_key_stay_apart(self) -> None:
        reader, _, _, problems = self.read_lines(
            record("AB", "C"), record("A", "BC"), key=("home", "note")
        )
        self.assertEqual((reader.duplicates, problems), (0, []))

    def test_every_problem_of_a_record_is_reported_in_the_order_of_the_checks(self) -> None:
        rules = {
            "key": ("note",),
            "required": ("home",),
            "expected": {"year": 2026},
            "digits": {"home": 2},
            "limits": {"amount": (-100, 100), "acres": (-1, 1)},
            "copy": ("note",),
        }
        good = record("12", "N\0", "2026", "5", "99.9", "9999")
        bad = record("", "N\0", "7.0", "+5", "100", "BAD")

        reader, rows, _, problems = self.read_lines(good, good, "", bad + "\xa0", **rules)

        self.assertEqual(
            problems,
            [
                (1, 1, "nul", "note", None),
                (3, 4, "length", None, 51),
                (3, 4, "unexpected", "year", None),
                (3, 4, "blank", "home", None),
                (3, 4, "digits", "home", None),
                (3, 4, "malformed", "acres", None),
                (3, 4, "not_plain", "year", None),
                (3, 4, "not_plain", "seq", None),
                (3, 4, "too_large", "amount", None),
                (3, 4, "conflict", None, None),
                (3, 4, "nul", "note", None),
            ],
        )
        self.assertEqual(reader.problem_counts["not_plain"], 2)
        self.assertEqual(reader.problem_counts["nul"], 2)
        # It refuses nothing.
        self.assertEqual(rows[1], (3, "", "N\0", None, 5, Decimal(100), None))

    def test_an_expected_number_is_given_with_the_one_that_was_read(self) -> None:
        _, _, _, problems = self.read_lines(
            *(record(year="2026", seq=raw) for raw in ("2026", "2025", "", "+2026")),
            *(record(year=raw, seq="2026") for raw in ("2025", "0000", "BAD")),
            expected={"year": 2026, "seq": 2026},
        )
        self.assertEqual(
            [found[2:] for found in problems],
            [
                ("unexpected", "seq", 2025),
                ("unexpected", "seq", 0),
                ("not_plain", "seq", None),
                ("unexpected", "year", 2025),
                ("unexpected", "year", None),
                ("unexpected", "year", None),
                ("malformed", "year", None),
                ("not_plain", "year", None),
            ],
        )

    def test_digits_are_counted_as_python_sees_them(self) -> None:
        homes = {"0123": True, "012": False, " 123": False, "12 4": False, "\xb9\xb2\xb34": True}
        homes |= {"": False, "\xbc123": False, "-123": False}
        _, _, _, problems = self.read_lines(
            *(record(home, "x") for home in homes), digits={"home": 4}
        )
        self.assertEqual(
            [found[0] for found in problems],
            [number for number, good in enumerate(homes.values(), 1) if not good],
        )

    def test_digits_of_several_fields_are_checked_in_the_order_of_the_layout(self) -> None:
        for digits in ({"home": 4, "note": 4}, {"note": 4, "home": 4}):
            _, _, _, problems = self.read_lines(record("1", "2"), digits=digits)
            self.assertEqual([found[3] for found in problems], ["home", "note"])

    def test_limits_are_the_first_numbers_that_do_not_fit(self) -> None:
        half = Decimal("99.995")
        cases = {
            "99.994": True,
            "99.995": False,
            "99.9949999": True,
            "-99.994": True,
            "-99.995": False,
            "100": False,
            "9.9E1": True,
            "1E2": False,
            "1E9999999": False,
            "0E9999999": True,
            "0E1073741822": True,
            "0E1073741823": False,
            "0E-16383": True,
            "0E-16384": False,
            "1E-9999": True,
            "1E-16383": True,
            "1E-16384": False,
            "12E-16384": False,
            "": True,
        }
        _, _, _, problems = self.read_lines(
            *(record(f"H{number}", amount=raw) for number, raw in enumerate(cases)),
            limits={"amount": (-half, half)},
        )
        self.assertEqual(
            [found[0] for found in problems],
            [number for number, fits in enumerate(cases.values(), 1) if not fits],
        )
        self.assertEqual({found[2] for found in problems}, {"too_large"})

    def test_limits_apply_to_whole_numbers_and_after_the_division(self) -> None:
        _, _, _, problems = self.read_lines(
            record(seq="99", acres="9999"),
            record(seq="100", acres="10000"),
            record(seq="-100", acres="1E9999999"),
            limits={"seq": (-100, 100), "acres": (-1, 1)},
        )
        self.assertEqual(
            [found[2:4] for found in problems],
            [
                ("too_large", "seq"),
                ("too_large", "acres"),
                ("not_plain", "seq"),
                ("too_large", "seq"),
                ("too_large", "acres"),
            ],
        )

    def test_a_layout_or_a_rule_without_sense_is_refused(self) -> None:
        self.path.write_bytes(b"")
        text, number = ("a", 0, 5, "text"), ("n", 5, 9, "decimal")
        for name, fields, rules in (
            ("kind", [("a", 0, 5, "money")], {}),
            ("position", [("a", 5, 5, "text")], {}),
            ("a name twice", [text, text], {}),
            ("a wide number", [("n", 0, 19, "whole")], {}),
            ("unknown key", [text], {"key": ["b"]}),
            ("unknown column", [text], {"copy": ["b"]}),
            ("places of a text", [text], {"implied_places": {"a": 4}}),
            ("places of no field", [text], {"implied_places": {"b": 4}}),
            ("limits of a text", [text], {"limits": {"a": (0, 1)}}),
            ("a limit that is no number", [number], {"limits": {"n": (Decimal("NaN"), 1)}}),
            ("digits of a number", [number], {"digits": {"n": 4}}),
            ("an expected decimal", [number], {"expected": {"n": 4}}),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                hcad_fast.PacsReader(self.path, fields, **rules)


class RunningTests(PacsReaderTestCase):
    def test_other_threads_run_while_it_reads(self) -> None:
        """It waits here for what another thread writes, which needs the interpreter's lock.

        In a process of its own, because holding the lock would stop the tests for good.
        """
        script = """
import os, sys, threading
import hcad_fast

os.mkfifo(sys.argv[1])
opened = threading.Event()

def write():
    with open(sys.argv[1], "wb", buffering=0) as pipe:
        pipe.write(b"one \\n" * 1001)
        opened.wait()
        pipe.write(b"two \\n")

threading.Thread(target=write).start()
reader = hcad_fast.PacsReader(sys.argv[1], [("word", 0, 4, "text")], rows=("word",))
opened.set()
print([row for batch in reader for row in batch.rows])
"""
        ended = subprocess.run(
            [sys.executable, "-c", script, self.path], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(ended.stderr, "")
        self.assertEqual(ended.stdout, "[(1, 'one'), (1002, 'two')]\n")

    def test_a_large_file_comes_in_parts(self) -> None:
        self.path.write_bytes(b"".join(b"%-50d\r\n" % number for number in range(100_000)))
        reader = hcad_fast.PacsReader(self.path, FIELDS, rows=("home",))
        sizes = [len(batch.rows) for batch in reader]
        self.assertEqual(reader.records, 100_000)
        self.assertGreater(len(sizes), 3)
        self.assertLess(max(sizes), 30_000)
