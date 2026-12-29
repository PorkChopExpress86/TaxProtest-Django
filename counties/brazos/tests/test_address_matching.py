"""The match of BCAD's addresses with the county's address points. Every address is made up."""

from __future__ import annotations

from django.test import SimpleTestCase

from counties.brazos.address_matching import (
    AddressPoint,
    MatchTier,
    Placement,
    SitusAddress,
    Unplaced,
    match_addresses,
    street_addresses,
)

#: About 111 m north, and about 11 m north.
HUNDRED_METRES = 0.001
TEN_METRES = 0.0001


def point(
    number: str,
    street_name: str,
    street_type: str = "",
    *,
    direction_before: str = "",
    direction_after: str = "",
    unit: str = "",
    community: str = "BRYAN",
    north: float = 0.0,
) -> AddressPoint:
    """A point at a fixed place, moved north by ``north`` degrees."""
    return AddressPoint(
        number=number,
        street_name=street_name,
        street_type=street_type,
        direction_before=direction_before,
        direction_after=direction_after,
        unit=unit,
        postal_community=community,
        postal_code="77801",
        latitude=30.0 + north,
        longitude=-96.0,
    )


class AddressMatchingTestCase(SimpleTestCase):
    def match(self, address: str, *points: AddressPoint, city: str = "") -> Placement | Unplaced:
        return match_addresses(points, {"1": SitusAddress(address, city, "")})["1"]

    def assert_placed(
        self,
        tier: MatchTier,
        address: str,
        *points: AddressPoint,
        north: float = 0.0,
        city: str = "",
    ) -> None:
        match = self.match(address, *points, city=city)
        self.assertIsInstance(match, Placement, (address, match))
        self.assertEqual(match.tier, tier, address)
        self.assertAlmostEqual(match.latitude, 30.0 + north, places=9, msg=address)
        self.assertAlmostEqual(match.longitude, -96.0, places=9, msg=address)


class ExactTierTests(AddressMatchingTestCase):
    def test_same_number_street_and_unit(self):
        self.assert_placed(
            MatchTier.EXACT,
            "12 HERON ST 7",
            point("12", "HERON", "ST", unit="6", north=HUNDRED_METRES),
            point("12", "HERON", "ST", unit="7"),
            point("14", "HERON", "ST", unit="7", north=HUNDRED_METRES),
            point("12", "EGRET", "ST", unit="7", north=HUNDRED_METRES),
        )

    def test_unit_is_compared_without_its_designator_and_separators(self):
        for address, unit in (
            ("12 HERON ST #701", "701"),
            ("12 HERON ST I-4", "I4"),
            ("12 HERON ST 21", "BL 21"),
            ("12 HERON ST BLDG2", "BL 2"),
            ("12 HERON ST UNIT 9A", "9 A"),
            ("12 HERON ST 9A", "9-A"),
            ("12 HERON ST A-D", "A-D"),
            ("12 HERON ST A&B", "A & B"),
            ("12 HERON PKWY S 1626", "1626"),
        ):
            street_type = "PKWY" if "PKWY" in address else "ST"
            with self.subTest(address, unit=unit):
                self.assert_placed(
                    MatchTier.EXACT,
                    address,
                    point(
                        "12",
                        "HERON",
                        street_type,
                        direction_after="S" if " S " in address else "",
                        unit=unit,
                    ),
                    point("12", "HERON", street_type, unit="OTHER", north=HUNDRED_METRES),
                )

    def test_two_numbers_of_a_unit_do_not_run_together(self):
        self.assert_placed(
            MatchTier.EXACT,
            "12 HERON ST 1-12",
            point("12", "HERON", "ST", unit="112", north=HUNDRED_METRES),
            point("12", "HERON", "ST", unit="1-12"),
        )

    def test_unit_and_building_of_the_same_number_are_told_apart(self):
        unit = point("12", "HERON", "DR", unit="2")
        building = point("12", "HERON", "DR", unit="BL 2", north=HUNDRED_METRES)
        for address, tier, north in (
            ("12 HERON DR 2", MatchTier.EXACT, 0.0),
            ("12 HERON DR #2", MatchTier.EXACT, 0.0),
            ("12 HERON DR BLDG 2", MatchTier.EXACT, HUNDRED_METRES),
            ("12 HERON DRIVE 2", MatchTier.NO_STREET_TYPE, 0.0),
            ("12 HERON DRIVE BLDG 2", MatchTier.NO_STREET_TYPE, HUNDRED_METRES),
        ):
            with self.subTest(address):
                self.assert_placed(tier, address, unit, building, north=north)
        for spelling in ("BL 2", "BLD 2", "BLDG 2"):
            with self.subTest(county=spelling):
                spelled = point("12", "HERON", "DR", unit=spelling, north=HUNDRED_METRES)
                self.assert_placed(MatchTier.EXACT, "12 HERON DR 2", unit, spelled)
        # Where the county has only one of them, it answers for both.
        self.assert_placed(MatchTier.EXACT, "12 HERON DR 2", building, north=HUNDRED_METRES)
        self.assert_placed(MatchTier.EXACT, "12 HERON DR BLDG 2", unit)

    def test_building_that_the_county_does_not_hold_is_not_told_apart(self):
        points = (
            point("12", "HERON", "DR", unit="5"),
            point("12", "HERON", "DR", unit="BL 6", north=HUNDRED_METRES),
        )
        for address in ("12 HERON DR 7", "12 HERON DR BLDG 7"):
            with self.subTest(address):
                self.assertEqual(self.match(address, *points), Unplaced.POINTS_APART)

    def test_road_prefix_is_part_of_the_street_name(self):
        for address, name, direction in (
            ("9120 FM 9901", "FM 9901", ""),
            ("9120 SH-99", "SH 99", ""),
            ("9120 SH 99 S", "SH 99", "S"),
            ("9120 OSR", "OSR", ""),
        ):
            with self.subTest(address):
                self.assert_placed(
                    MatchTier.EXACT, address, point("9120", name, direction_after=direction)
                )
        self.assertEqual(
            self.match("9120 FM 9901", point("9120", "FM 9902")), Unplaced.NO_ADDRESS_POINT
        )

    def test_direction_counts_the_same_before_and_after_the_street(self):
        self.assert_placed(
            MatchTier.EXACT, "12 W HERON AV", point("12", "HERON", "AV", direction_after="W")
        )
        self.assert_placed(
            MatchTier.EXACT, "12 HERON AV W", point("12", "HERON", "AV", direction_before="W")
        )

    def test_spelling_that_is_not_part_of_a_street_name(self):
        for address, name in (
            ("12 HERON (PVT) LN", "HERON"),
            ("12 heron (cs) ln.", "HERON"),
            ("12 HERON LN (PVT", "HERON"),
            ("12 HERONS REST LN", "HERON'S REST"),
            ("12 HERON-EGRET LN", "HERON EGRET"),
            ("12 HERON CUT-OFF LN", "HERON CUT-OFF"),
            ("12 H&E LN", "H & E"),
        ):
            with self.subTest(address):
                self.assert_placed(MatchTier.EXACT, address, point("12", name, "LN"))

    def test_street_that_ends_in_a_word_for_a_type(self):
        """The county gives some of these streets no type, and leaves the word in the name."""
        self.assert_placed(MatchTier.EXACT, "12 HERON PARK", point("12", "HERON PARK"))
        self.assert_placed(MatchTier.EXACT, "12 HERON PARK LN", point("12", "HERON PARK", "LN"))
        self.assert_placed(MatchTier.EXACT, "12 AVENUE E", point("12", "AVENUE E"))

    def test_longest_street_name_wins(self):
        self.assert_placed(
            MatchTier.EXACT,
            "12 HERON MAIN C",
            point("12", "HERON MAIN", unit="C", north=HUNDRED_METRES),
            point("12", "HERON MAIN C"),
        )


class BuildingTierTests(AddressMatchingTestCase):
    def test_unit_that_the_county_does_not_hold(self):
        self.assert_placed(MatchTier.BUILDING, "12 HERON ST 7", point("12", "HERON", "ST"))
        self.assert_placed(
            MatchTier.BUILDING,
            "12 HERON ST 7",
            point("12", "HERON", "ST", unit="5"),
            point("12", "HERON", "ST", unit="6", north=TEN_METRES),
            north=TEN_METRES / 2,
        )

    def test_address_without_a_unit_at_a_building_with_units(self):
        self.assert_placed(MatchTier.BUILDING, "12 HERON ST", point("12", "HERON", "ST", unit="A"))


class NoStreetTypeTierTests(AddressMatchingTestCase):
    def test_type_that_the_two_sources_spell_differently(self):
        for theirs, ours in (
            ("CIR", "CR"),
            ("CIRCLE", "CR"),
            ("PKY", "PW"),
            ("PKWY", "PW"),
            ("STREET", "ST"),
            ("AVE", "AV"),
            ("LOOP", "LO"),
            ("TRAIL", "TR"),
        ):
            with self.subTest(theirs):
                self.assert_placed(
                    MatchTier.NO_STREET_TYPE,
                    f"12 HERON {theirs}",
                    point("12", "HERON", "DR", north=HUNDRED_METRES),
                    point("12", "HERON", ours),
                )

    def test_same_type_wins_even_when_its_unit_is_not_held(self):
        self.assert_placed(
            MatchTier.NO_STREET_TYPE,
            "12 HERON CIR 7",
            point("12", "HERON", "DR", unit="7", north=HUNDRED_METRES),
            point("12", "HERON", "CR"),
        )

    def test_unit_is_used_where_the_county_holds_it(self):
        self.assert_placed(
            MatchTier.NO_STREET_TYPE,
            "12 HERON CIR 7",
            point("12", "HERON", "CR", unit="6", north=HUNDRED_METRES),
            point("12", "HERON", "CR", unit="7"),
        )

    def test_another_type_or_a_missing_one(self):
        self.assert_placed(MatchTier.NO_STREET_TYPE, "12 HERON ST", point("12", "HERON", "CT"))
        self.assert_placed(MatchTier.NO_STREET_TYPE, "12 HERON ST", point("12", "HERON"))
        self.assert_placed(MatchTier.NO_STREET_TYPE, "12 HERON", point("12", "HERON", "CT"))


class CityTests(AddressMatchingTestCase):
    """Bryan and College Station each have streets of the same name."""

    def test_point_of_the_other_city_is_ignored_where_another_point_answers(self):
        bryan = point("12", "HERON", "ST", community="BRYAN")
        for community in ("COLLEGE STATION", "College Station "):
            station = point("12", "HERON", "ST", community=community, north=HUNDRED_METRES)
            with self.subTest(community):
                self.assert_placed(MatchTier.EXACT, "12 HERON ST", bryan, station, city="BRYAN")
                self.assert_placed(
                    MatchTier.EXACT,
                    "12 HERON ST",
                    bryan,
                    station,
                    city="College Station",
                    north=HUNDRED_METRES,
                )

    def test_city_goes_before_the_type_and_the_unit(self):
        self.assert_placed(
            MatchTier.NO_STREET_TYPE,
            "12 HERON ST 7",
            point("12", "HERON", "ST", unit="7", community="COLLEGE STATION", north=HUNDRED_METRES),
            point("12", "HERON", "LN"),
            city="BRYAN",
        )

    def test_only_point_answers_also_from_the_other_city(self):
        """Near the border the two sources often name different cities for one home."""
        self.assert_placed(
            MatchTier.EXACT,
            "12 HERON ST",
            point("12", "HERON", "ST", community="COLLEGE STATION"),
            city="BRYAN",
        )

    def test_longest_street_name_wins_also_in_the_other_city(self):
        self.assert_placed(
            MatchTier.EXACT,
            "12 HERON PLACE",
            point("12", "HERON PLACE", community="COLLEGE STATION"),
            point("12", "HERON", "PL", north=HUNDRED_METRES),
            city="BRYAN",
        )

    def test_names_that_do_not_tell_the_two_cities_apart_decide_nothing(self):
        """A home with a Bryan address can stand outside the city, in "BRAZOS CO"."""
        for city, community in (
            ("", "COLLEGE STATION"),
            ("BRYAN", ""),
            ("BRYAN", "BRAZOS CO"),
            ("COLLEGE STATION", "TAMU"),
            ("WELLBORN", "COLLEGE STATION"),
        ):
            with self.subTest(city, county=community):
                match = self.match(
                    "12 HERON ST",
                    point("12", "HERON", "ST", community=city or "BRYAN"),
                    point("12", "HERON", "ST", community=community, north=HUNDRED_METRES),
                    city=city,
                )
                self.assertEqual(match, Unplaced.POINTS_APART)


class RefusedMatchTests(AddressMatchingTestCase):
    def test_direction_that_differs_or_that_only_one_side_has(self):
        for address, before in (
            ("12 E HERON", "W"),
            ("12 E HERON", ""),
            ("12 HERON", "W"),
            ("12 HERON S", ""),
        ):
            with self.subTest(address, county=before):
                match = self.match(address, point("12", "HERON", direction_before=before))
                self.assertEqual(match, Unplaced.DIRECTION)

    def test_refused_direction_does_not_fall_through_to_a_street_of_another_type(self):
        match = self.match(
            "12 E HERON ST",
            point("12", "HERON", "ST", direction_before="W"),
            point("12", "HERON", "LN", direction_before="E"),
        )
        self.assertEqual(match, Unplaced.DIRECTION)

    def test_points_in_different_places(self):
        points = (
            point("12", "HERON", "ST", unit="7"),
            point("12", "HERON", "ST", unit="7", north=HUNDRED_METRES),
        )
        for address in ("12 HERON ST 7", "12 HERON ST 8", "12 HERON ST", "12 HERON DR 7"):
            with self.subTest(address):
                self.assertEqual(self.match(address, *points), Unplaced.POINTS_APART)

    def test_refused_points_do_not_fall_through_to_a_street_of_another_type(self):
        match = self.match(
            "12 HERON ST",
            point("12", "HERON", "ST"),
            point("12", "HERON", "ST", north=HUNDRED_METRES),
            point("12", "HERON", "LN"),
        )
        self.assertEqual(match, Unplaced.POINTS_APART)

    def test_sixty_metres_is_the_limit_between_any_two_points(self):
        near = [point("12", "HERON", "ST", north=metres / 111_195) for metres in (0, 59)]
        chain = [point("12", "HERON", "ST", north=metres / 111_195) for metres in (0, 31, 61)]
        self.assert_placed(MatchTier.EXACT, "12 HERON ST", *near, north=29.5 / 111_195)
        self.assertEqual(self.match("12 HERON ST", *chain), Unplaced.POINTS_APART)

    def test_distance_east_is_shorter_than_the_same_degrees_north(self):
        """0.0006 degrees is 67 m north and 58 m east, at 30 degrees north."""
        west = point("12", "HERON", "ST")
        east = AddressPoint(**{**vars(west), "longitude": -95.9994})
        north = AddressPoint(**{**vars(west), "latitude": 30.0006})
        self.assertIsInstance(self.match("12 HERON ST", west, east), Placement)
        self.assertEqual(self.match("12 HERON ST", west, north), Unplaced.POINTS_APART)

    def test_address_without_a_house_number(self):
        for address in ("", "   ", "HERON ST", "HERON (PVT) LN", "0 HERON ST", "FM 9901"):
            with self.subTest(address):
                match = self.match(address, point("0", "HERON", "ST"), point("", "HERON", "LN"))
                self.assertEqual(match, Unplaced.NO_HOUSE_NUMBER)

    def test_address_that_the_county_does_not_hold(self):
        heron = point("12", "HERON", "ST")
        for address in ("14 HERON ST", "12 EGRET ST", "12 HERON HILL ST", "12", "12 HERON ST DR"):
            with self.subTest(address):
                self.assertEqual(self.match(address, heron), Unplaced.NO_ADDRESS_POINT)


class SeveralAddressesTests(AddressMatchingTestCase):
    def test_each_property_gets_its_own_answer(self):
        matches = match_addresses(
            [point("12", "HERON", "ST"), point("14", "HERON", "ST", north=HUNDRED_METRES)],
            {
                key: SitusAddress(street, "BRYAN", "77801")
                for key, street in (
                    ("1", "12 HERON ST"),
                    ("2", "14 HERON ST"),
                    ("3", "16 HERON ST"),
                )
            },
        )
        self.assertEqual(
            matches,
            {
                "1": Placement(MatchTier.EXACT, 30.0, -96.0),
                "2": Placement(MatchTier.EXACT, 30.001, -96.0),
                "3": Unplaced.NO_ADDRESS_POINT,
            },
        )


class StreetAddressTests(SimpleTestCase):
    """What is left of BCAD's address for a geocoder, which knows streets and no units."""

    def assert_sent(self, address: str, expected: str, *streets: str) -> None:
        points = [point("1", street) for street in streets]
        self.assertEqual(street_addresses(points, {"1": address}), {"1": expected})

    def test_unit_after_a_street_of_the_county_is_left_out(self):
        for address, expected in (
            ("12 HERON 7", "12 HERON"),
            ("12 HERON ST #7", "12 HERON ST"),
            ("12 HERON ST E 7", "12 HERON ST E"),
            ("12 W HERON ST A-101", "12 W HERON ST"),
            ("12 HERON ST", "12 HERON ST"),
        ):
            with self.subTest(address):
                self.assert_sent(address, expected, "HERON")

    def test_longest_street_of_the_county_wins(self):
        self.assert_sent("12 AVENUE B 7", "12 AVENUE B", "AVENUE", "AVENUE B")
        self.assert_sent("12 FM 159 7", "12 FM 159", "FM 159")

    def test_unit_after_the_type_of_an_unknown_street_is_left_out(self):
        self.assert_sent("12 EGRET DR 7", "12 EGRET DR", "HERON")
        self.assert_sent("12 EGRET PARK LN 7", "12 EGRET PARK LN", "HERON")

    def test_word_that_can_be_a_street_name_stays(self):
        """Without a street or a type that the reading knows, nothing says that "159" is a unit."""
        self.assert_sent("12 FM 159", "12 FM 159", "HERON")
        self.assert_sent("12 AVENUE B", "12 AVENUE B", "HERON")
        self.assert_sent("12 W AVENUE B", "12 W AVENUE B", "HERON")

    def test_marks_of_the_roll_are_left_out(self):
        for address in ("12 EGRET (PVT) DR 7", "12 EGRET DR (COB)", "12  egret dr. (PVT"):
            with self.subTest(address):
                self.assert_sent(address, "12 EGRET DR")
