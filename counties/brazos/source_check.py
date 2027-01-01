"""The BCAD source check: does BCAD offer other Brazos files or tax rates than the ones in use?

It reads BCAD's two download pages and asks for the size and date of the files that it compares. It
also compares the rates on BCAD's tax-rate page with the stored ones. It loads nothing. What it
finds is stored as the warnings of an Import operation, which Django admin lists.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo

import requests
from django.core.management.base import CommandError

from counties.brazos.models import BrazosPropertySnapshot, SnapshotOutcome
from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    BCAD_RATES_URL,
    GIS_PORTAL_URL,
    NO_UNIT_ROWS,
    USER_AGENT,
    adopted_rates_page,
    certified_export_links,
    gis_archive_link,
    gis_archive_links,
    quoted,
    several_exports_message,
)
from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import TaxUnitRate

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

TEXAS = ZoneInfo("America/Chicago")

CERTIFIED_EXPORT = "certified export"
GIS_ARCHIVE = "GIS archive"
TAX_RATE_PAGE = "tax-rate page"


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
    """Compare BCAD's files and tax rates with ours and record the result, changing no data.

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
    layers = _answer(failures, _gis_archives)

    complete = {year for year in exports or () if year is not None and year in (layers or ())}
    if exports and layers and (newer := max(complete, default=published)) > published:
        if _answer(failures, lambda: (_only_export(exports, newer), _only_layer(layers, newer))):
            # An operator told of the published year's files too would load two years, one by one.
            return [
                f"BCAD has posted property data for {newer}. The published data is for "
                f"{published}. {_load_with(newer)}"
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
    has_layer = layers is not None and published in layers
    if layers and has_layer:
        gis_url = _answer(failures, lambda: _only_layer(layers, published))
        if gis_url and snapshot.outcome == SnapshotOutcome.COMPLETED:
            others.append(
                _answer(
                    failures, lambda: _another(GIS_ARCHIVE, published, kept.get("gis"), gis_url)
                )
            )
    # Kept apart: the refresh command does not depend on the rates.
    rate_failures: list[str] = []
    rate_warning = _answer(rate_failures, lambda: _other_rates(published, rate_failures))
    warnings = []
    if found := [other for other in others if other is not None]:
        warnings.append(
            _another_file(
                published, found, no_layer=bool(layers) and not has_layer, sure=not failures
            )
        )

    newest = max((year for year in exports or () if year is not None), default=published)
    if layers and newest > published and newest not in layers:
        gis_year = max(layers)
        missing = f"refresh_brazos_annual cannot load {newest} until its GIS archive is there too"
        if gis_year > newest:
            missing += f", and cannot load {gis_year} until its certified export is there too"
        warnings.append(
            f"BCAD has posted the {newest} certified export, but its newest GIS archive is for "
            f"{gis_year}. The published data is for {published}. {missing}."
        )
    if rate_warning:
        warnings.append(rate_warning)
    return [*warnings, *failures, *rate_failures]


def _answer(failures: list[str], question: Callable[[], _T]) -> _T | None:
    """Ask ``question``, or add the warning that says why it stayed open to ``failures``."""
    try:
        return question()
    except _CheckFailed as exc:
        failures.append(str(exc))
        return None


def _another_file(year: int, found: list[_Another], *, no_layer: bool, sure: bool) -> str:
    """Say which files BCAD offers for the published ``year`` that were not published.

    The refresh needs both files of the year, so its command is named only when nothing about them
    stayed open.
    """
    kinds = " and ".join(other.kind for other in found)
    posted = max(other.posted for other in found).astimezone(TEXAS)
    warning = f"BCAD has posted another {year} {kinds}, dated {posted:%Y-%m-%d}."
    if no_layer:
        return (
            f"{warning} refresh_brazos_annual cannot load it now, because BCAD lists no GIS "
            f"archive for {year}."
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


def _gis_archives() -> dict[int, list[str]]:
    return _read_page("GIS page", GIS_PORTAL_URL, gis_archive_links)


def _read_page(name: str, url: str, read: Callable[[str, str], _T]) -> _T:
    page = _ask("GET", url, name)
    try:
        return read(page.text, url)
    except CommandError as exc:
        raise _not_checked(name, str(exc)) from exc


def _other_rates(year: int, failures: list[str]) -> str | None:
    """Say how the rates on BCAD's page differ from the stored ones of the published ``year``.

    A page of another year says nothing. The rows that could not be read are added to ``failures``.
    """
    page = _read_page(TAX_RATE_PAGE, BCAD_RATES_URL, adopted_rates_page)
    if page.year is None:
        raise _not_checked(TAX_RATE_PAGE, f"its heading names no year: '{page.heading}'")
    if page.year != year:
        return None
    try:
        adopted = page.read()
    except CommandError as exc:
        raise _not_checked(TAX_RATE_PAGE, str(exc)) from exc
    if not adopted.rates and not adopted.at_zero:
        raise _not_checked(TAX_RATE_PAGE, NO_UNIT_ROWS)
    if adopted.unread:
        reason = f"these rows could not be read: {quoted(adopted.unread)}"
        failures.append(str(_not_checked(TAX_RATE_PAGE, reason)))

    # The last row of a unit counts, as in the import, and a rate counts before a 0.
    posted = {code: _as_stored(rate) for code, _, rate in adopted.rates}
    names = adopted.at_zero | {code: name for code, name, _ in adopted.rates}
    stored = dict(
        TaxUnitRate.objects.filter(county="brazos", tax_year=year).values_list(
            "tax_unit_code", "adopted_rate"
        )
    )
    load = "Load them with: python manage.py import_brazos_tax_rates."
    if not stored:
        if not posted:
            return None
        return (
            f"BCAD has posted the {year} tax rates, and none are stored, so reports show no tax "
            f"totals. {load}"
        )
    differ = sorted(code for code in names if posted.get(code) != stored.get(code))
    if not differ:
        return None
    units = ", ".join(f"{code} ({names[code]})" for code in differ)
    return f"BCAD's {year} tax rates differ from the stored ones for: {units}. {load}"


def _as_stored(rate: Decimal) -> Decimal:
    """``rate`` as PostgreSQL rounds it for its column."""
    places = TaxUnitRate._meta.get_field("adopted_rate").decimal_places
    return rate.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)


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


def _only_layer(layers: dict[int, list[str]], year: int) -> str:
    """The address of the one GIS archive for ``year``, which ``layers`` has."""
    try:
        return gis_archive_link(layers, year)
    except CommandError as exc:
        raise _not_checked("GIS page", str(exc)) from exc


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
