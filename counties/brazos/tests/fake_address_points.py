"""A stand-in for the state's address-point service. Every address in it is made up."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from counties.brazos.address_points import ADDRESS_POINTS_URL

#: The most rows that the service puts on a page, whatever it is asked for.
PAGE_LIMIT = 2000

Feature = dict[str, dict[str, object] | None]


def feature(number: str, street_name: str, street_type: str | None = None, **changes) -> Feature:
    """A row as the service sends it: a part that the address does not have is null."""
    geometry = {"x": changes.pop("x", -96.35), "y": changes.pop("y", 30.65)}
    attributes = {
        "add_number": number,
        "st_predir": None,
        "st_name": street_name,
        "st_postyp": street_type,
        "st_posdir": None,
        "unit": None,
        "post_comm": "BRYAN",
        "post_code": "77801",
        "date_acq": "2026-04-08",
    }
    return {"attributes": attributes | changes, "geometry": geometry}


class FakeAddressPoints:
    """Answers the queries for ``features`` in pages, and lists their parameters in ``queries``.

    ``answers`` replaces the answers to the first queries, in order: an error to raise, a status, or
    the JSON to send. ``None`` leaves that query its own answer. ``count`` replaces the total.
    """

    def __init__(self, *features: Feature) -> None:
        self.features = list(features)
        self.answers: list[Exception | int | dict | None] = []
        self.count: int | None = None
        self.queries: list[dict[str, str]] = []

    @contextmanager
    def online(self) -> Iterator[FakeAddressPoints]:
        """Stand in for the service, without waits between two attempts."""
        with (
            patch("requests.adapters.HTTPAdapter.send", new=self._send),
            patch("counties.brazos.address_points.RETRY_DELAYS", (0, 0)),
        ):
            yield self

    def _send(
        self, request: requests.PreparedRequest, *, timeout: float | None = None, **kwargs
    ) -> requests.Response:
        address = urlsplit(str(request.url))
        if f"{address.scheme}://{address.netloc}{address.path}" != ADDRESS_POINTS_URL:
            raise AssertionError(f"The command asked for {request.url}")
        if timeout is None:
            raise AssertionError(f"{request.url} has no timeout")
        query = {name: values[0] for name, values in parse_qs(address.query).items()}
        self.queries.append(query)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        status = answer if isinstance(answer, int) else 200
        body = answer if isinstance(answer, dict) else self._answer(query)
        response = requests.Response()
        response.status_code = status
        response.request = request
        response.url = str(request.url)
        response.raw = BytesIO(json.dumps(body).encode())
        return response

    def _answer(self, query: dict[str, str]) -> dict:
        if query.get("where") != "fips=48041" or query.get("f") != "json":
            return {"error": {"code": 400, "message": "Unable to complete operation."}}
        if query.get("returnCountOnly") == "true":
            return {"count": len(self.features) if self.count is None else self.count}
        if query.get("outSR") != "4326" or query.get("orderByFields") != "objectid":
            raise AssertionError(f"Positions in another system, or pages in no order: {query}")
        start = int(query["resultOffset"])
        end = start + min(int(query["resultRecordCount"]), PAGE_LIMIT)
        wanted = query["outFields"].split(",")
        page: dict = {"features": []}
        for objectid, row in enumerate(self.features[start:end], start=start + 1):
            attributes = {"objectid": objectid, **(row["attributes"] or {})}
            page["features"].append(
                {**row, "attributes": {name: attributes[name] for name in wanted}}
            )
        if end < len(self.features):
            page["exceededTransferLimit"] = True
        return page
