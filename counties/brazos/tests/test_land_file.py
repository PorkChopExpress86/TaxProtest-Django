"""What an import makes of an odd ``APPRAISAL_LAND_DETAIL.TXT``: the stored rows, or the refusal."""

from __future__ import annotations

import zipfile
from decimal import Decimal

from django.core.management.base import CommandError

from counties.brazos.models import PropertyLand
from counties.brazos.portal import certified_archive_name
from counties.brazos.tests.test_bcad_archives import JULY, YEAR
from counties.brazos.tests.test_load_brazos_cad import _line
from counties.brazos.tests.test_stored_roll import (
    LAND,
    PROP,
    SECOND,
    StoredRollTestCase,
    numbered,
    roll,
)
from counties.common.models import ImportOperation

LENGTH = 199
KEY_OR_YEAR = f"CAD preflight failed PACS key/year integrity for {LAND}."


def land(
    prop_id: str = PROP,
    *,
    seq: str = "000000000001",
    year: str = str(YEAR),
    code: str = "A1",
    description: str = "LOT",
    acreage: str = "00000000002500",
    value: str = "00000000050000",
) -> str:
    return _line(
        LENGTH,
        {
            (0, 12): prop_id,
            (12, 16): year,
            (16, 28): seq,
            (28, 32): code,
            (38, 63): description,
            (69, 83): acreage,
            (140, 154): value,
        },
    )


def wrong_length(line: int, length: int) -> str:
    return (
        f"CAD preflight failed PACS record length for {LAND}, line {line}: {length} characters, "
        f"but the file's records have {LENGTH}."
    )


def malformed(name: str, row: int) -> str:
    return f"Malformed numeric {name} in {LAND}, row {row}."


def stored() -> list[tuple]:
    """What is published, in the order in which it was written."""
    columns = ("prop_id", "land_seq", "land_use_code", "land_use_description", "acreage")
    return list(PropertyLand.objects.order_by("pk").values_list(*columns, "land_value"))


class LandFileTestCase(StoredRollTestCase):
    def stage_land(self, text: str) -> None:
        """Stage a roll whose land file holds exactly ``text``, one byte for each character."""
        with zipfile.ZipFile(self.downloads / certified_archive_name(YEAR), "w") as archive:
            for filename, lines in roll().items():
                content = text if filename == LAND else "\r\n".join([*lines, ""])
                archive.writestr(JULY + filename, content.encode("latin-1"))

    def publish_land(self, text: str) -> ImportOperation:
        self.stage_land(text)
        self.publish("load_brazos_cad")
        return self.latest_operation()

    def assert_refused(self, message: str, *records: str) -> None:
        self.stage_land("".join(f"{record}\r\n" for record in records))
        with self.assertRaises(CommandError) as refusal:
            self.load()
        self.assertEqual(str(refusal.exception), message)
        self.assert_nothing_stored(message)


class StoredLandTests(LandFileTestCase):
    """Each record's rows, whatever its text looks like."""

    def test_numbers_are_stored_exactly(self):
        amounts = {
            "1_000.50": "1000.50",
            "5E4": "50000.00",
            "+12.345": "12.35",
            "-7.125": "-7.13",
            "-0.0": "0.00",
            "0.005": "0.01",
            "": None,
            "00000000000000": "0.00",
            # A binary fraction holds neither of these.
            "90071992547.41": "90071992547.41",
            "1.005": "1.01",
        }
        acreages = {
            "1_0000": "1.0000",
            "5E4": "5.0000",
            "+12345": "1.2345",
            "-5": "-0.0005",
            "": None,
            "00000000000000": "0.0000",
            "0.5": "0.0001",
            "0.4": "0.0000",
            "25000.0": "2.5000",
        }
        self.publish_land(
            "".join(
                land(seq=numbered(seq), value=raw) + "\r\n" for seq, raw in enumerate(amounts, 1)
            )
            + "".join(
                land(SECOND, seq=numbered(seq), acreage=raw) + "\r\n"
                for seq, raw in enumerate(acreages, 1)
            )
        )

        for column, home, cases in (("land_value", PROP, amounts), ("acreage", SECOND, acreages)):
            rows = PropertyLand.objects.filter(prop_id=home).order_by("land_seq")
            for (raw, expected), row in zip(cases.items(), rows, strict=True):
                with self.subTest(column=column, raw=raw):
                    value = getattr(row, column)
                    self.assertEqual(None if value is None else str(value), expected)

    def test_text_loses_only_the_spaces_that_python_sees(self):
        """Also the one byte spaces of latin-1, 0x85 and 0xA0, and the separators 0x1C to 0x1F."""
        texts = {
            "\xa0\x85JOS\xc9 \xa0 \x1c\x1f PE\xd1A\t\x0b": "JOS\xc9 PE\xd1A",
            "A\x0cB\\N\\.": "A B\\N\\.",
            "\x1b\x7f\x80\xad": "\x1b\x7f\x80\xad",
            "\xa0": "",
        }
        self.publish_land(
            "".join(
                land(seq=numbered(seq), description=raw) + "\r\n" for seq, raw in enumerate(texts)
            )
        )

        self.assertEqual([row[3] for row in stored()], list(texts.values()))

    def test_a_record_that_line_breaks_split_is_one_row(self):
        for name, line_break in (("LF", "\n"), ("CR", "\r"), ("CRLF", "\r\n")):
            with self.subTest(name):
                split = land(PROP, description=f"ONE{line_break}TWO", value="7")

                operation = self.publish_land(f"{split}\r\n{land(SECOND)}\r\n")

                self.assertEqual(
                    stored(),
                    [
                        (PROP, 1, "A1", "ONE TWO", Decimal("0.2500"), Decimal(7)),
                        (SECOND, 1, "A1", "LOT", Decimal("0.2500"), Decimal(50000)),
                    ],
                )
                self.assertEqual(operation.evidence["cad_inspection"]["records_by_file"][LAND], 2)

    def test_every_line_end_and_blank_lines_are_read(self):
        records = [land(seq=numbered(seq)) for seq in range(1, 6)]
        for end in ("\r\n", "\n", "\r"):
            with self.subTest(end=end):
                first, second, *others = records
                self.publish_land(f"{end}{first}{end} {end}{second}{end}" + end.join(others))

                self.assertEqual([row[1] for row in stored()], [1, 2, 3, 4, 5])

    def test_copies_are_dropped_counted_and_named_in_a_warning(self):
        """A copy has the same values. Its characters can differ, and where it stands."""
        operation = self.publish_land(
            "\r\n".join(
                [
                    land(PROP, description="A  LOT", acreage="2500", value="5"),
                    land(SECOND),
                    land(PROP, description=" A LOT", acreage="2500.0", value="005"),
                    land(SECOND),
                    land(SECOND),
                ]
            )
        )

        self.assertEqual(len(stored()), 2)
        inspected = operation.evidence["cad_inspection"]
        self.assertEqual(inspected["records_by_file"][LAND], 5)
        self.assertEqual(inspected["duplicates_by_file"][LAND], 3)
        self.assertEqual(
            operation.warnings, [f"{JULY}{LAND}: dropped 3 exact duplicate source rows"]
        )
        self.assertEqual(operation.candidate.evidence["cad"][LAND], 2)


class RefusedLandTests(LandFileTestCase):
    """The refusal is that of the first bad record, and of the first check that it fails."""

    def test_each_check_has_its_message(self):
        cases = {
            "too long": (land() + "x", wrong_length(2, 200)),
            "cut off": (land()[:190], wrong_length(2, 190)),
            "another year": (land(year="2025"), KEY_OR_YEAR),
            "no year": (land(year="0000"), KEY_OR_YEAR),
            "no home": (land(prop_id="\xa0"), KEY_OR_YEAR),
            "a short key": (
                land(prop_id="10013"),
                f"Invalid canonical property key in {LAND}, row 2.",
            ),
            "NaN": (land(value="NaN"), malformed("land_value", 2)),
            "sNaN": (land(acreage="sNaN12"), malformed("acreage", 2)),
            "Infinity": (land(value="-Infinity"), malformed("land_value", 2)),
            "a word": (land(value="BAD"), malformed("land_value", 2)),
            "a fraction": (land(seq="1.5"), malformed("land_seq", 2)),
            "an underscore": (land(seq="1_000"), malformed("land_seq", 2)),
            "too large for its column": (land(acreage="1000000000000"), malformed("acreage", 2)),
            "another value": (land(value="1"), f"Conflicting canonical key in {LAND}, row 2."),
        }
        for name, (record, message) in cases.items():
            with self.subTest(name):
                self.assert_refused(message, land(), record, land(SECOND))

    def test_a_value_written_differently_is_another_value(self):
        """As the text of a Decimal: 1.0 and 1.00 differ."""
        conflict = f"Conflicting canonical key in {LAND}, row 2."
        for first, second in (("1.0", "1.00"), ("0", "-0"), ("100", "1E2"), ("0", "")):
            with self.subTest(first=first, second=second):
                self.assert_refused(conflict, land(value=first), land(value=second))

    def test_of_two_bad_records_the_first_is_named(self):
        bad_number, no_year, cut_off = land(value="BAD"), land(year=""), land()[:100]
        for name, records, message in (
            ("number, year", (bad_number, no_year), malformed("land_value", 2)),
            ("year, number", (no_year, bad_number), KEY_OR_YEAR),
            ("number, length", (bad_number, cut_off), malformed("land_value", 2)),
            ("length, number", (cut_off, bad_number), wrong_length(2, 100)),
        ):
            with self.subTest(name):
                self.assert_refused(message, land(), *records, land(SECOND))

    def test_of_two_faults_of_one_record_the_first_check_is_named(self):
        for name, record, message in (
            ("length and year", land(year="2025")[:180], wrong_length(2, 180)),
            ("year and key", land("10013", year="2025"), KEY_OR_YEAR),
            (
                "key and number",
                land("10013", value="BAD"),
                f"Invalid canonical property key in {LAND}, row 2.",
            ),
            # No number before digits only, and both before the size of a column.
            ("digits and number", land(seq="7.0", value="BAD"), malformed("land_value", 2)),
            ("two numbers", land(acreage="BAD", value="BAD"), malformed("acreage", 2)),
            (
                "size and digits",
                land(seq="+7", acreage="1000000000000"),
                malformed("land_seq", 2),
            ),
            (
                "size and conflict",
                land(value="1000000000000"),
                malformed("land_value", 2),
            ),
        ):
            with self.subTest(name):
                self.assert_refused(message, land(), record, land(SECOND))

    def test_a_blank_line_counts_for_the_line_but_not_for_the_row(self):
        self.assert_refused(malformed("land_value", 2), land(), "", land(value="BAD"))
        self.assert_refused(wrong_length(3, 100), land(), "", land()[:100])

    def test_a_split_record_is_one_row_and_several_lines(self):
        split = land(description="ONE\nTWO")
        self.assert_refused(malformed("land_value", 2), split, land(SECOND, value="BAD"))
        self.assert_refused(wrong_length(3, 100), split, land(SECOND)[:100], land(SECOND))

    def test_a_thousand_blank_lines_hide_the_length_of_the_records(self):
        """They count among the lines that show it."""
        self.assert_refused(
            f"CAD preflight failed PACS record length for {LAND}, line 1001: 199 characters, "
            "but the file's records have 0.",
            *[""] * 1000,
            land(),
        )
        self.publish_land("\r\n" * 999 + land())
        self.assertEqual(len(stored()), 1)

    def test_a_key_with_a_raised_digit_is_read(self):
        """The check of the key is Python's isdigit, which takes it."""
        self.publish_land(f"{land()}\r\n{land(PROP[:11] + chr(0xB2))}\r\n")
        self.assertEqual([row[0] for row in stored()], [PROP, PROP[:11] + "\xb2"])

    def test_a_file_without_a_record_is_refused(self):
        self.assert_refused(KEY_OR_YEAR)
        self.assert_refused(KEY_OR_YEAR, "", "  ")

    def test_a_nul_character_stops_the_load_with_the_text_of_the_driver(self):
        """Inspection lets it pass, because it is no fault of the format."""
        self.stage_land(land(description="A\0B") + "\r\n")

        with self.assertRaises(ValueError) as refusal:
            self.load()

        text = "A string literal cannot contain NUL (0x00) characters."
        self.assertEqual(str(refusal.exception), text)
        self.assert_nothing_stored(text)
