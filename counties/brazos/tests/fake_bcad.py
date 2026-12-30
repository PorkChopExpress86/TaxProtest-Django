"""A stand-in for BCAD's site, for the imports that download from it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import patch

import requests

from counties.brazos.portal import BCAD_PORTAL_URL, BCAD_RATES_URL, GIS_PORTAL_URL


class FakeBcad:
    """Answers the requests of ``requests`` with real responses, and lists them in ``requests``.

    ``links`` holds each page's links as text and address, ``files`` the content of each address,
    also of the tax-rate page.
    ``heads`` replaces the answer to HEAD of an address: an error to raise, or a status and headers.
    ``pages`` replaces the answer of a page: an error to raise, or a status. ``failed_downloads``
    does the same for the download of a file, and leaves its HEAD alone.
    """

    def __init__(self) -> None:
        self.links: dict[str, list[tuple[str, str]]] = {BCAD_PORTAL_URL: [], GIS_PORTAL_URL: []}
        self.files: dict[str, bytes] = {}
        self.heads: dict[str, Exception | tuple[int, dict[str, str]]] = {}
        self.pages: dict[str, Exception | int] = {}
        self.failed_downloads: dict[str, Exception | int] = {}
        self.requests: list[tuple[str, str]] = []

    @property
    def downloaded(self) -> list[str]:
        """The addresses of the files that were downloaded, in order."""
        pages = {*self.links, BCAD_RATES_URL}
        return [url for method, url in self.requests if method == "GET" and url not in pages]

    @contextmanager
    def online(self) -> Iterator[FakeBcad]:
        """Stand in for the site, starting with an empty list of requests."""
        self.requests = []
        with patch("requests.adapters.HTTPAdapter.send", new=self._send):
            yield self

    def _send(
        self, request: requests.PreparedRequest, *, timeout: float | None = None, **kwargs
    ) -> requests.Response:
        method, url = str(request.method), str(request.url)
        self.requests.append((method, url))
        if timeout is None:
            raise AssertionError(f"{method} {url} has no timeout")
        failures = self.pages if method == "HEAD" else {**self.failed_downloads, **self.pages}
        if url in failures:
            failure = failures[url]
            if isinstance(failure, Exception):
                raise failure
            return self._response(request, failure, b"")
        if url in self.links:
            links = (f'<a href="{address}">{text}</a>' for text, address in self.links[url])
            return self._response(request, 200, "\n".join(links).encode())
        if method == "HEAD" and url in self.heads:
            answer = self.heads[url]
            if isinstance(answer, Exception):
                raise answer
            return self._response(request, answer[0], b"", answer[1])
        if url not in self.files:
            raise AssertionError(f"The import asked for {method} {url}")
        content = self.files[url]
        body = b"" if method == "HEAD" else content
        return self._response(request, 200, body, {"Content-Length": str(len(content))})

    @staticmethod
    def _response(
        request: requests.PreparedRequest,
        status: int,
        body: bytes,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response.request = request
        response.url = str(request.url)
        response.headers.update(headers or {})
        response.raw = BytesIO(body)
        return response
