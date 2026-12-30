"""Match the situs addresses of BCAD's roll with the address points of Brazos County's 911 data.

This module has the rules alone: it reads no database and sends no request. ``match_addresses``
takes points and addresses, and says for each address where it is, or why nothing says so.
``street_addresses`` rewrites BCAD's addresses for a geocoder.

An address is matched by its house number, street name, street type, direction and unit. A match
can ignore the unit or the type (``MatchTier``), and never the direction: the same number east and
west on one road can be kilometres apart. The city only chooses between points
(``_without_other_city``).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations
from statistics import fmean

#: Points at most this far apart are one building.
BUILDING_METRES = 60
EARTH_RADIUS_METRES = 6_371_009

#: The words for a street type, under the form that the county writes.
STREET_TYPE_WORDS = {
    "AV": ("AVE", "AVENUE"),
    "BL": ("BLVD", "BOULEVARD"),
    "CR": ("CIR", "CIRCLE"),
    "CT": ("COURT", "CRT"),
    "CV": ("COVE",),
    "DR": ("DRIVE",),
    "FW": ("FWY", "FREEWAY"),
    "LN": ("LANE",),
    "LO": ("LOOP", "LP"),
    "PK": ("PARK",),
    "PL": ("PLACE",),
    "PT": ("POINT",),
    "PW": ("PKWY", "PKY", "PARKWAY"),
    "PZ": ("PLAZA", "PLZ"),
    "RD": ("ROAD",),
    "ST": ("STREET",),
    "TE": ("TER", "TERRACE"),
    "TR": ("TRAIL", "TRL"),
    "WY": ("WAY",),
}
STREET_TYPES = {
    word: county_form
    for county_form, words in STREET_TYPE_WORDS.items()
    for word in (county_form, *words)
}
DIRECTIONS = frozenset("NSEW")
#: The cities that both sources name, and that have streets of the same name. The county's other
#: names, such as "BRAZOS CO", do not say which city an address of BCAD has.
CITIES = frozenset({"BRYAN", "COLLEGE STATION"})

#: BCAD's note of who keeps up a street, such as "(PVT)". One at the end can have lost its bracket.
PARENTHESIS = re.compile(r"\([^)]*(?:\)|$)")
#: The hyphen of "SH-30", and the one between two words.
WORD_HYPHEN = re.compile(r"\b(?<=FM|SH|US|IH|CR)-(?=\d)|(?<=[A-Z]{2})-(?=[A-Z]{2})")
UNIT_DESIGNATOR = re.compile(r"#|(?<![A-Z0-9])(?:APT|BL|BLD|BLDG|LOT|SP|STE|TRLR|UNIT)(?![A-Z])")
BUILDING_DESIGNATOR = re.compile(r"(?<![A-Z0-9])(?:BL|BLD|BLDG)(?![A-Z])")
#: A word that can be a unit: one that has a digit, a letter, or letters such as "A-D" and "A&B".
UNIT_WORD = re.compile(r"\S*\d\S*|[A-Z](?:[-&][A-Z]?)?")


class MatchTier(StrEnum):
    """What a match ignored, tightest first. The Import operation stores the values.

    ``enrich_brazos_address_points --check-accuracy`` measures how far each is from the parcels.
    """

    #: Nothing: the number, the street, its type as it is spelled and the unit are the same.
    EXACT = "exact"
    #: The unit, which is another one or is missing on one side.
    BUILDING = "building"
    #: The street type, which is spelled differently, is another one, or is missing on one side.
    #: Another type is most often another name for the same street: the 666 homes with a parcel that
    #: such a point places are a median 8 m and at most 207 m from it (measured 2026-12-29).
    #: Also the unit, when no point that ``_place`` keeps by type
    #: and direction has the same one.
    NO_STREET_TYPE = "no_street_type"


class Unplaced(StrEnum):
    """Why an address has no position. The Import operation stores the values."""

    #: Only the direction differs, or only one side has one.
    DIRECTION = "direction"
    #: The points that answer are not one building.
    POINTS_APART = "points_apart"
    NO_ADDRESS_POINT = "no_address_point"
    NO_HOUSE_NUMBER = "no_house_number"


@dataclass(frozen=True)
class SitusAddress:
    """An address of BCAD's roll. The city and the ZIP can be empty."""

    street: str
    city: str
    postal_code: str


@dataclass(frozen=True)
class AddressPoint:
    """One address point, with the county's own spelling. A part that it does not have is empty."""

    number: str
    direction_before: str
    street_name: str
    street_type: str
    direction_after: str
    unit: str
    postal_community: str
    postal_code: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Placement:
    """The position of an address, and how it was matched."""

    tier: MatchTier
    latitude: float
    longitude: float


@dataclass(frozen=True)
class _Street:
    """What follows the house number, comparable between the two sources."""

    name: tuple[str, ...]
    type_word: str
    directions: frozenset[str]
    unit: str
    #: Whether ``unit`` is the number of a building. The county can hold "2" and "BL 2" apart.
    is_building: bool

    @property
    def type(self) -> str:
        return STREET_TYPES.get(self.type_word, self.type_word)


@dataclass(frozen=True)
class _Reading(_Street):
    """One way to read an address of BCAD, which does not say where its unit starts."""

    #: The words before the unit, as the address has them.
    before_unit: tuple[str, ...]


_Candidates = list[tuple[_Street, AddressPoint]]


def match_addresses(
    points: Iterable[AddressPoint], addresses: Mapping[str, SitusAddress]
) -> dict[str, Placement | Unplaced]:
    """Match each address, under the key that ``addresses`` gives it.

    Points of the other city are left out first (``_without_other_city``). Among the others, the
    tightest tier that a point answers decides. When its points are apart the address is
    refused, and no looser tier is tried: it would only hide the doubt.
    """
    index: defaultdict[tuple[str, tuple[str, ...]], _Candidates] = defaultdict(list)
    for point in points:
        street = _point_street(point)
        index[point.number.strip(), street.name].append((street, point))
    return {key: _match(address, index) for key, address in addresses.items()}


def street_addresses(
    points: Iterable[AddressPoint], addresses: Mapping[str, str]
) -> dict[str, str]:
    """Each address as a geocoder takes it: without BCAD's notes, and without a known unit.

    What follows a street that the county has, under any house number, is a unit. So is what follows
    a street type. Otherwise the address keeps all its words: in "FM 159" the number is no unit.
    """
    names = {tuple(_words(point.street_name)) for point in points}
    return {key: _street_address(address, names) for key, address in addresses.items()}


def _street_address(address: str, names: Collection[tuple[str, ...]]) -> str:
    number, *words = _words(address) or [""]
    readings = sorted(_readings(words), key=lambda reading: -len(reading.name))
    known = [reading for reading in readings if reading.name in names]
    # "W AVENUE B" is no avenue with the name "W".
    typed = [
        reading for reading in readings if reading.type_word and reading.name[0] not in DIRECTIONS
    ]
    street = next((reading.before_unit for reading in known or typed), words)
    return " ".join([number, *street])


def _match(
    address: SitusAddress, index: Mapping[tuple[str, tuple[str, ...]], _Candidates]
) -> Placement | Unplaced:
    number, *words = _words(address.street) or [""]
    if not (number.isdecimal() and int(number)):
        return Unplaced.NO_HOUSE_NUMBER
    # The longest name that the county has: "AVENUE B" before "AVENUE" with a unit "B".
    for street in sorted(_readings(words), key=lambda reading: -len(reading.name)):
        candidates = index.get((number, street.name))
        if candidates:
            return _place(street, _without_other_city(address.city, candidates))
    return Unplaced.NO_ADDRESS_POINT


def _without_other_city(city: str, candidates: _Candidates) -> _Candidates:
    """``candidates`` without the points of the other city, unless all of them are there.

    Near the border the two sources often name different cities for one home. Of 189 homes with a
    parcel that only points of the other city place, 188 are within 1 km of it, and the geocoder
    knows few of them (measured 2026-12-29). The ZIP is not used: it differs for 3 homes in 10.
    """
    others = CITIES - {_city(city)}
    if len(others) == len(CITIES):
        return candidates
    return [
        found for found in candidates if _city(found[1].postal_community) not in others
    ] or candidates


def _city(name: str) -> str:
    return name.strip().upper()


def _place(street: _Street, candidates: _Candidates) -> Placement | Unplaced:
    # Points of the same type win, so that "OAK CIR" goes to "OAK CR" and not to "OAK DR".
    same_type = [found for found in candidates if found[0].type == street.type]
    agreeing = [
        found for found in same_type or candidates if found[0].directions == street.directions
    ]
    if not agreeing:
        return Unplaced.DIRECTION

    def same_spelling(other: _Street) -> bool:
        return other.type_word == street.type_word

    def same_unit(other: _Street) -> bool:
        return other.unit == street.unit

    tiers: Sequence[tuple[MatchTier, Callable[[_Street], bool]]] = (
        (MatchTier.EXACT, lambda other: same_spelling(other) and same_unit(other)),
        (MatchTier.BUILDING, same_spelling),
        (MatchTier.NO_STREET_TYPE, same_unit),
    )
    for tier, answers in tiers:
        found = [(other, point) for other, point in agreeing if answers(other)]
        if found:
            # A unit and a building of the same number each answer for the other when it is missing.
            same_kind = [
                (other, point)
                for other, point in found
                if same_unit(other) and other.is_building == street.is_building
            ]
            return _position(tier, [point for _, point in same_kind or found])
    return _position(MatchTier.NO_STREET_TYPE, [point for _, point in agreeing])


def _position(tier: MatchTier, points: list[AddressPoint]) -> Placement | Unplaced:
    """The middle of ``points``, when they are one building."""
    # Compared two by two: in a chain of near points, the ends can be far apart.
    places = {(point.latitude, point.longitude) for point in points}
    if any(metres_between(one, other) > BUILDING_METRES for one, other in combinations(places, 2)):
        return Unplaced.POINTS_APART
    return Placement(
        tier,
        latitude=fmean(point.latitude for point in points),
        longitude=fmean(point.longitude for point in points),
    )


def metres_between(one: tuple[float, float], other: tuple[float, float]) -> float:
    """The distance between two near positions, taking the ground between them as flat."""
    north = math.radians(one[0] - other[0])
    east = math.radians(one[1] - other[1]) * math.cos(math.radians(one[0]))
    return EARTH_RADIUS_METRES * math.hypot(north, east)


def _words(text: str) -> list[str]:
    text = PARENTHESIS.sub(" ", text.upper()).replace("'", "").replace(".", " ")
    return WORD_HYPHEN.sub(" ", re.sub(r"\s*&\s*", "&", text)).split()


def _point_street(point: AddressPoint) -> _Street:
    directions = {point.direction_before.strip().upper(), point.direction_after.strip().upper()}
    return _Street(
        name=tuple(_words(point.street_name)),
        type_word=point.street_type.strip().upper(),
        directions=frozenset(directions - {""}),
        unit=_unit(point.unit),
        is_building=_is_building(point.unit),
    )


def _readings(words: list[str]) -> Iterator[_Reading]:
    """Every way to read ``words`` as a street and a unit.

    BCAD's address does not say where the street name ends: "HERON PARK" can be a name, or a name
    and a type. A direction letter after the street is always read as a direction, not as a unit.
    """
    for start in (0, 1) if words and words[0] in DIRECTIONS else (0,):
        for end in range(start + 1, len(words) + 1):
            rest = words[end:]
            type_word = rest.pop(0) if rest and rest[0] in STREET_TYPES else ""
            directions = set(words[:start])
            if rest and rest[0] in DIRECTIONS:
                directions.add(rest.pop(0))
            unit_words = UNIT_DESIGNATOR.sub(" ", " ".join(rest)).split()
            if all(UNIT_WORD.fullmatch(word) for word in unit_words):
                yield _Reading(
                    name=tuple(words[start:end]),
                    type_word=type_word,
                    directions=frozenset(directions),
                    unit=_unit(" ".join(rest)),
                    is_building=_is_building(" ".join(rest)),
                    before_unit=tuple(words[: len(words) - len(rest)]),
                )


def _unit(text: str) -> str:
    """A unit without its designator: "#9A", "9-A" and "BL 9 A" are "9A".

    A hyphen stays between two numbers, so that "1-12" is not "112".
    """
    unit = UNIT_DESIGNATOR.sub(" ", text.upper()).strip()
    unit = re.sub(r"(?<=\d)[^A-Z0-9]+(?=\d)", "-", unit)
    return re.sub(r"[^A-Z0-9-]|(?<!\d)-|-(?!\d)", "", unit)


def _is_building(unit: str) -> bool:
    return BUILDING_DESIGNATOR.search(unit.upper()) is not None
