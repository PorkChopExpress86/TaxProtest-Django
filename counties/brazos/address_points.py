"""Read the address points of Brazos County's 911 data.

The Texas Geographic Information Office publishes them as its StratMap Address Points service. The
whole county is read, page by page, and never one property at a time: it is a public service, and
one query for each property would take hours. A read that is not the whole county fails, because a
missing point looks the same as an address that the county does not have.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import requests

from counties.brazos.address_matching import AddressPoint
from counties.brazos.portal import USER_AGENT

ADDRESS_POINTS_URL = (
    "https://feature.geographic.texas.gov/arcgis/rest/services/Address_Points/"
    "stratmap_address_points_48_most_recent/MapServer/0/query"
)
#: The query of every page. 48041 is Brazos County, and 4326 the system of latitude and longitude.
#: The service answers a quoted county with an error.
ADDRESS_POINTS_QUERY = {
    "where": "fips=48041",
    "outFields": (
        "objectid,add_number,st_predir,st_name,st_postyp,st_posdir,unit,post_comm,post_code,date_acq"
    ),
    "orderByFields": "objectid",
    "outSR": "4326",
    "f": "json",
}
#: The most rows that the service puts on a page.
PAGE_ROWS = 2000
REQUEST_TIMEOUT = 60  # seconds
#: How long to wait before each repeat of a failed request, in seconds.
RETRY_DELAYS = (2, 10)


class AddressPointSourceError(Exception):
    """The county's address points could not be read in full."""


@dataclass(frozen=True)
class AddressPointSource:
    """The address points of the whole county, as one read returned them."""

    points: tuple[AddressPoint, ...]
    #: Every row of the service, also one without a position, which ``points`` leaves out.
    points_read: int
    #: The year in which the state acquired the points.
    source_year: int
    #: A digest of the rows as they were read. Two equal reads have the same one.
    sha256: str

    @property
    def points_without_position(self) -> int:
        return self.points_read - len(self.points)


def read_address_points(*, log: Callable[[str], object]) -> AddressPointSource:
    """Read every address point of the county, or raise ``AddressPointSourceError``."""
    log(f"Reading the county's address points: {ADDRESS_POINTS_URL}")
    rows = list(_rows())
    if len({row["attributes"]["objectid"] for row in rows}) != len(rows):
        raise AddressPointSourceError("The address-point service sent the same row twice.")
    points = tuple(point for row in rows if (point := _point(row)) is not None)
    return AddressPointSource(
        points=points,
        points_read=len(rows),
        source_year=_source_year(rows),
        sha256=hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
    )


def _rows() -> Iterator[dict]:
    """Yield as many rows as the service counted, or raise."""
    with requests.Session() as session:
        count = _query(session, "count", {"returnCountOnly": "true"})["count"]
        if not count:
            raise AddressPointSourceError(
                "The address-point service holds no points for Brazos County."
            )
        for offset in range(0, count, PAGE_ROWS):
            page = _query(
                session, "features", {"resultOffset": offset, "resultRecordCount": PAGE_ROWS}
            )
            rows, due = page["features"], min(PAGE_ROWS, count - offset)
            if len(rows) != due:
                raise AddressPointSourceError(
                    f"The address-point service sent {len(rows):,} rows where {due:,} were due, "
                    f"from row {offset:,} of {count:,}."
                )
            yield from rows
        if page.get("exceededTransferLimit"):
            raise AddressPointSourceError(
                f"The address-point service holds more rows than the {count:,} it counted."
            )


def _query(session: requests.Session, wanted: str, parameters: dict[str, str | int]) -> dict:
    """Return the answer to one query, which has ``wanted``. A request that fails is repeated."""
    for delay in RETRY_DELAYS:
        try:
            return _answer(session, wanted, parameters)
        except (requests.RequestException, AddressPointSourceError):
            time.sleep(delay)
    try:
        return _answer(session, wanted, parameters)
    except (requests.RequestException, AddressPointSourceError) as exc:
        raise AddressPointSourceError(f"Could not read the county's address points: {exc}") from exc


def _answer(session: requests.Session, wanted: str, parameters: dict[str, str | int]) -> dict:
    """Send one query once. An error of the service comes with the status of a success."""
    response = session.get(
        ADDRESS_POINTS_URL,
        params={**ADDRESS_POINTS_QUERY, **parameters},
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    answer = response.json()
    if isinstance(answer, dict):
        if "error" in answer:
            raise AddressPointSourceError(f"the service answered with an error: {answer['error']}")
        if isinstance(answer.get(wanted), (int, list)):
            return answer
    raise AddressPointSourceError(f'the service answered without "{wanted}"')


def _point(row: dict) -> AddressPoint | None:
    """The address point of ``row``, or ``None`` when it has no position."""
    geometry = row.get("geometry") or {}
    try:
        latitude, longitude = float(geometry["y"]), float(geometry["x"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None  # The service writes "NaN" for an empty geometry.

    def text(field: str) -> str:
        return str(row["attributes"].get(field) or "").strip()

    return AddressPoint(
        number=text("add_number"),
        direction_before=text("st_predir"),
        street_name=text("st_name"),
        street_type=text("st_postyp"),
        direction_after=text("st_posdir"),
        unit=text("unit"),
        postal_community=text("post_comm"),
        postal_code=text("post_code"),
        latitude=latitude,
        longitude=longitude,
    )


def _source_year(rows: list[dict]) -> int:
    """The one year in which the rows were acquired. Raises when they are of several years."""
    dates = {str(row["attributes"].get("date_acq") or "") for row in rows}
    if not all(re.match(r"\d{4}-\d{2}-\d{2}", date) for date in dates):
        raise AddressPointSourceError("The county has address points without a date.")
    years = sorted({int(date[:4]) for date in dates})
    if len(years) > 1:
        raise AddressPointSourceError(
            f"The county's address points are of several years: {', '.join(map(str, years))}."
        )
    return years[0]
