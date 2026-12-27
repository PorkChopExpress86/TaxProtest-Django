"""The BCAD source check: does BCAD offer other Brazos files than the published ones?

It reads BCAD's two download pages and asks for the size and date of the files that it compares, and
loads nothing. What it finds is stored as the warnings of an Import operation, which Django admin
lists.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo

import requests
from django.core.management.base import CommandError

from counties.brazos.gis_refresh import GIS_PORTAL_URL, newest_gis_archive
from counties.brazos.models import BrazosPropertySnapshot, SnapshotOutcome
from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    USER_AGENT,
    certified_export_links,
    several_exports_message,
)
from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

TEXAS = ZoneInfo("America/Chicago")

CERTIFIED_EXPORT = "certified export"
GIS_ARCHIVE = "GIS archive"


class _CheckFailed(Exception):
    """A question stayed open; the message is the warning that says why."""


def _not_checked(name: str, reason: str) -> _CheckFailed:
    return _CheckFailed(f"BCAD's {name} could not be checked: {reason}")


def _not_compared(file: str, reason: str) -> _CheckFailed:
    return _CheckFailed(f"BCAD's {file} could not be compared with the published one: {reason}")


@dataclass(frozen=True)
class _Another:
    """A file that BCAD offers in place of a published one."""

    kind: str
    posted: datetime


def run_source_check(*, origin: str) -> ImportOperation:
    """Compare BCAD's files with the published ones and record the result, changing no data.

    Raises ``WriterConflict``, and records a failed operation, while another operation holds the
    county writer.
    """
    # An open operation holds the county writer, so BCAD is asked before it opens.
    warnings = _find_warnings()
    for warning in warnings:
        logger.warning(warning)
    with audited_operation("brazos", "source_check", origin=origin) as operation:
        operation.warnings.extend(warnings)
    return operation


def _find_warnings() -> list[str]:
    snapshot = BrazosPropertySnapshot.objects.filter(is_active=True).first()
    if snapshot is None:
        return []
    published = snapshot.tax_year
    failures: list[str] = []
    exports = _answer(failures, _certified_exports)
    newest_gis = _answer(failures, _newest_gis_archive)
    gis_url, gis_year = newest_gis or (None, None)

    if exports and gis_year and gis_year > published and gis_year in exports:
        if _answer(failures, lambda: _only_export(exports, gis_year)):
            # An operator told of the published year's files too would load two years, one by one.
            return [
                f"BCAD has posted property data for {gis_year}. The published data is for "
                f"{published}. {_load_with(gis_year)}"
            ]

    kept = _kept_archives()
    others: list[_Another | None] = []
    if exports:
        others.append(
            _answer(
                failures,
                lambda: _another(
                    CERTIFIED_EXPORT, published, kept.get("cad"), _only_export(exports, published)
                ),
            )
        )
    if gis_url and gis_year == published and snapshot.outcome == SnapshotOutcome.COMPLETED:
        others.append(
            _answer(failures, lambda: _another(GIS_ARCHIVE, published, kept.get("gis"), gis_url))
        )
    warnings = []
    if found := [other for other in others if other is not None]:
        warnings.append(_another_file(published, found, gis_year, sure=not failures))

    newest = max((year for year in exports or () if year is not None), default=published)
    if gis_year and newest > published and newest != gis_year:
        missing = (
            f"refresh_brazos_annual cannot load {newest} until its GIS archive is there too."
            if newest > gis_year
            else f"refresh_brazos_annual cannot load {newest}, and cannot load {gis_year} until "
            "its certified export is there too."
        )
        warnings.append(
            f"BCAD has posted the {newest} certified export, but its newest GIS archive is for "
            f"{gis_year}. The published data is for {published}. {missing}"
        )
    return [*warnings, *failures]


def _answer(failures: list[str], question: Callable[[], _T]) -> _T | None:
    """Ask ``question``, or add the warning that says why it stayed open to ``failures``."""
    try:
        return question()
    except _CheckFailed as exc:
        failures.append(str(exc))
        return None


def _another_file(year: int, found: list[_Another], gis_year: int | None, *, sure: bool) -> str:
    """Say which files BCAD offers for the published ``year`` that were not published.

    The refresh needs both files of the year, so its command is named only when nothing about them
    stayed open.
    """
    kinds = " and ".join(other.kind for other in found)
    posted = max(other.posted for other in found).astimezone(TEXAS)
    warning = f"BCAD has posted another {year} {kinds}, dated {posted:%Y-%m-%d}."
    if gis_year is not None and gis_year != year:
        return (
            f"{warning} refresh_brazos_annual cannot load it now, because BCAD's newest GIS "
            f"archive is for {gis_year}."
        )
    return f"{warning} {_load_with(year)}" if sure else warning


def _load_with(year: int) -> str:
    # --force, because an earlier import, also a history import, can have kept an older zip.
    return (
        f"Load it with: python manage.py refresh_brazos_annual --year {year} --force. It "
        "publishes at once unless it is held for review."
    )


def _kept_archives() -> dict[str, Path]:
    """The archive of each stage that the published candidate kept."""
    # Only this column: a candidate's evidence can be very large.
    sources = (
        ImportCandidate.objects.filter(county="brazos", state=CandidateState.PUBLISHED)
        .values_list("sources", flat=True)
        .first()
    )
    kept: dict[str, Path] = {}
    for source in sources or ():
        # An import's own sources come before the ones it inherited, so the first counts.
        if source["path"].lower().endswith(".zip"):
            kept.setdefault(source.get("stage", ""), Path(source["path"]))
    return kept


def _certified_exports() -> dict[int | None, list[str]]:
    return _read_page("certified data page", BCAD_PORTAL_URL, certified_export_links)


def _newest_gis_archive() -> tuple[str, int]:
    return _read_page("GIS page", GIS_PORTAL_URL, newest_gis_archive)


def _read_page(name: str, url: str, read: Callable[[str, str], _T]) -> _T:
    page = _ask("GET", url, name)
    try:
        return read(page.text, url)
    except CommandError as exc:
        raise _not_checked(name, str(exc)) from exc


def _only_export(exports: dict[int | None, list[str]], year: int) -> str:
    """The address of the one certified export for ``year``: no import chooses between several."""
    addresses = exports.get(year, [])
    if len(addresses) == 1:
        return addresses[0]
    raise _not_checked(
        f"{year} {CERTIFIED_EXPORT}",
        (
            several_exports_message(year, addresses)
            if addresses
            else f"{BCAD_PORTAL_URL} lists no certified export for {year}"
        ),
    )


def _another(kind: str, year: int, archive: Path | None, url: str) -> _Another | None:
    """Compare the file at ``url`` with the kept ``archive``; ``None`` when it is the same."""
    file = f"{year} {kind}"
    if archive is None:
        raise _not_compared(file, "no zip is recorded for it")
    try:
        kept = archive.stat()
    except OSError as exc:
        raise _not_compared(file, f"the kept zip cannot be read: {exc}") from exc

    headers = _ask("HEAD", url, file).headers
    length = headers.get("Content-Length", "")
    size = int(length) if length.isdecimal() else 0
    if not size:
        raise _not_checked(file, f"the answer for {url} has no usable Content-Length")
    try:
        posted = parsedate_to_datetime(headers.get("Last-Modified", ""))
    except ValueError as exc:
        raise _not_checked(file, f"the answer for {url} has no usable Last-Modified") from exc
    # The kept file has the time of its download, so only a later date on BCAD's side counts.
    if size == kept.st_size and posted.timestamp() - kept.st_mtime <= 1:
        return None
    return _Another(kind, posted)


def _ask(method: str, url: str, name: str) -> requests.Response:
    """Ask BCAD once for ``url``; ``name`` is what a warning calls it."""
    try:
        answer = requests.request(
            method, url, headers={"User-Agent": USER_AGENT}, timeout=15, allow_redirects=True
        )
    except requests.RequestException as exc:
        raise _not_checked(name, f"the request for {url} failed: {exc}") from exc
    if answer.status_code != 200:
        raise _not_checked(name, f"BCAD answered {answer.status_code} for {url}")
    return answer
