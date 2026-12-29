"""How an answer of the US Census geocoder is read. Every address is made up."""

from __future__ import annotations

from django.test import SimpleTestCase

from counties.brazos.census_geocoder import (
    CensusGeocoderError,
    Geocode,
    NotGeocoded,
    read_answer,
)


def match(row: str, kind: str = "Non_Exact", position: str = "-96.36,30.67") -> str:
    """A row as the service sends it: the position is one column, with the longitude first."""
    return (
        f'"{row}","12 HERON ST, BRYAN, TX, 77801","Match","{kind}",'
        f'"12 HERON ST, BRYAN, TX, 77801","{position}","21813201","R"\n'
    )


def other(row: str, status: str) -> str:
    return f'"{row}","12 HERON ST, BRYAN, TX, 77801","{status}"\n'


class ReadAnswerTests(SimpleTestCase):
    def test_each_kind_of_row_in_any_order(self):
        answer = (
            other("4", "Tie") + match("2") + other("3", "No_Match") + match("1", "Exact") + "\n"
        )
        self.assertEqual(
            read_answer(answer, 4),
            [
                Geocode(exact=True, latitude=30.67, longitude=-96.36),
                Geocode(exact=False, latitude=30.67, longitude=-96.36),
                NotGeocoded.NO_MATCH,
                NotGeocoded.TIE,
            ],
        )

    def test_position_outside_the_county_is_no_place(self):
        for position in ("-95.36,30.67", "-97.36,30.67", "-96.36,29.67", "-96.36,31.67", "0,0"):
            with self.subTest(position):
                self.assertEqual(
                    read_answer(match("1", position=position), 1), [NotGeocoded.OUTSIDE_COUNTY]
                )

    def test_answer_that_cannot_be_read_is_refused(self):
        for name, answer, message in (
            ("page of HTML", "<!DOCTYPE html>\n<html><body>Error</body></html>", "row 1"),
            ("nothing", "", "answered for 0 of 2 addresses"),
            ("address without a row", match("1"), "answered for 1 of 2 addresses"),
            ("row that was not asked for", match("1") + match("3"), "row 2"),
            ("row before the first", match("1") + match("0"), "row 2"),
            ("two rows for one address", match("1") + match("1"), "row 2"),
            ("unknown status", match("1") + other("2", "Error"), "row 2"),
            (
                "position with an unknown status",
                match("1") + match("2").replace('"Match"', '"Maybe"'),
                "row 2",
            ),
            ("unknown kind of match", match("1") + match("2", "Perhaps"), "row 2"),
            ("no status", match("1") + '"2","12 HERON ST"\n', "row 2"),
            ("match without a position", match("1") + other("2", "Match"), "row 2"),
            ("empty position", match("1") + match("2", position=""), "row 2"),
            ("half a position", match("1") + match("2", position="-96.36"), "row 2"),
            ("position in words", match("1") + match("2", position="west,north"), "row 2"),
            ("position that is no number", match("1") + match("2", position="nan,nan"), "row 2"),
            ("quote that does not end", match("1") + '"2","12 HERON', "not CSV"),
        ):
            with (
                self.subTest(name),
                self.assertRaisesRegex(CensusGeocoderError, message) as raised,
            ):
                read_answer(answer, 2)
            # The Import operation stores the message, and an address in it could be a real home.
            self.assertNotIn("HERON", str(raised.exception))
