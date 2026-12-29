"""Ask the US Census geocoder where addresses are.

It works out a place along the street from the house number, so its position is on the street and
not at the building. It ignores the unit, so the units of one building get one position. The
addresses go in as few requests as the service allows, because it is a public service.
"""

from __future__ import annotations

import csv
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from io import StringIO
from itertools import batched

import requests

from counties.brazos.portal import USER_AGENT

CENSUS_GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
#: The version of the Census Bureau's streets that is asked: the newest one.
CENSUS_BENCHMARK = "Public_AR_Current"
#: The most addresses that the service takes in one request.
BATCH_ADDRESSES = 10_000
#: The service answers when it has placed the whole batch.
REQUEST_TIMEOUT = 300  # seconds
#: How long to wait before each repeat of a failed request, in seconds.
RETRY_DELAYS = (2, 10)

#: A box around Brazos County. Its address points reach from 30.38 to 30.97 north and from 96.60 to
#: 96.10 west.
COUNTY_LATITUDES = (30.3, 31.05)
COUNTY_LONGITUDES = (-96.7, -96.0)


class CensusGeocoderError(Exception):
    """The geocoder gave no answer that can be read in full."""


class NotGeocoded(StrEnum):
    """Why the geocoder places an address nowhere. The Import operation stores the values."""

    NO_MATCH = "no_match"
    #: Several places answer equally well.
    TIE = "tie"
    #: It found the address in another county.
    OUTSIDE_COUNTY = "outside_county"


@dataclass(frozen=True)
class SitusAddress:
    """An address to ask for. The city and the ZIP can be empty."""

    street: str
    city: str
    postal_code: str


@dataclass(frozen=True)
class Geocode:
    """The place on a street that the geocoder gives an address."""

    #: Whether the geocoder calls the match exact.
    exact: bool
    latitude: float
    longitude: float


def geocode(
    addresses: Mapping[str, SitusAddress], *, log: Callable[[str], object]
) -> dict[str, Geocode | NotGeocoded]:
    """Ask for every address, and return each answer under the key that ``addresses`` gives it.

    Raises ``CensusGeocoderError`` when the service cannot be asked, or does not answer for all.
    """
    answers: dict[str, Geocode | NotGeocoded] = {}
    for batch in batched(addresses, BATCH_ADDRESSES, strict=False):
        log(f"Asking the US Census geocoder for {len(batch):,} addresses: {CENSUS_GEOCODER_URL}")
        found = _ask([addresses[key] for key in batch])
        answers.update(zip(batch, found, strict=True))
    return answers


def _ask(addresses: Sequence[SitusAddress]) -> list[Geocode | NotGeocoded]:
    """Return the answer for each address. A request that fails is repeated."""
    for delay in RETRY_DELAYS:
        try:
            return _answer(addresses)
        except (requests.RequestException, CensusGeocoderError):
            time.sleep(delay)
    try:
        return _answer(addresses)
    except (requests.RequestException, CensusGeocoderError) as exc:
        raise CensusGeocoderError(f"Could not ask the US Census geocoder: {exc}") from exc


def _answer(addresses: Sequence[SitusAddress]) -> list[Geocode | NotGeocoded]:
    """Send one batch once. The rows are numbered from 1, so no account number is sent."""
    file = StringIO()
    csv.writer(file).writerows(
        (number, address.street, address.city, "TX", address.postal_code)
        for number, address in enumerate(addresses, start=1)
    )
    response = requests.post(
        CENSUS_GEOCODER_URL,
        data={"benchmark": CENSUS_BENCHMARK},
        files={"addressFile": ("addresses.csv", file.getvalue(), "text/csv")},
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return read_answer(response.text, len(addresses))


def read_answer(text: str, asked: int) -> list[Geocode | NotGeocoded]:
    """Read the answer to a batch of ``asked`` addresses, whose rows come in any order.

    Raises ``CensusGeocoderError`` unless it has one row that can be read for each address: an error
    page comes with the status of a success, and must not look like addresses without a match.
    """
    answers: dict[int, Geocode | NotGeocoded] = {}
    try:
        for position, row in enumerate(csv.reader(StringIO(text), strict=True), start=1):
            if not row:  # An empty line.
                continue
            try:
                number, answer = int(row[0]), _row_answer(row)
            except (IndexError, ValueError):
                number, answer = 0, None
            if answer is None or not 1 <= number <= asked or number in answers:
                raise CensusGeocoderError(f"row {position} of the answer cannot be read")
            answers[number] = answer
    except csv.Error as exc:
        raise CensusGeocoderError(f"the answer is not CSV: {exc}") from exc
    if len(answers) != asked:
        raise CensusGeocoderError(f"the service answered for {len(answers)} of {asked} addresses")
    return [answers[number] for number in range(1, asked + 1)]


def _row_answer(row: list[str]) -> Geocode | NotGeocoded:
    """The answer in one row. Raises ``IndexError`` or ``ValueError`` when it has none."""
    status = row[2]
    if status == "No_Match":
        return NotGeocoded.NO_MATCH
    if status == "Tie":
        return NotGeocoded.TIE
    kinds = {"Exact": True, "Non_Exact": False}
    if status != "Match" or row[3] not in kinds:
        raise ValueError(status)
    longitude, latitude = map(float, row[5].split(","))
    if not (math.isfinite(longitude) and math.isfinite(latitude)):
        raise ValueError(row[5])
    south, north = COUNTY_LATITUDES
    west, east = COUNTY_LONGITUDES
    if not (south <= latitude <= north and west <= longitude <= east):
        return NotGeocoded.OUTSIDE_COUNTY
    return Geocode(exact=kinds[row[3]], latitude=latitude, longitude=longitude)
