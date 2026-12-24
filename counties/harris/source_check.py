"""The HCAD source check: has HCAD posted newer property values than the published ones?

It asks HCAD's server only for the size and date of files, and loads nothing. What it finds is
stored as the warnings of an Import operation, which Django admin lists.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from django.utils import timezone

from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline import DownloadManager, ETLConfig
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

logger = logging.getLogger(__name__)

HOUSTON = ZoneInfo("America/Chicago")

#: What a full import of a new year cannot do without. It can use the undated parcels.
_NEW_YEAR_SOURCES = (HcadSourceId.REAL_ACCOUNT_OWNER, HcadSourceId.REAL_BUILDING_LAND)


class _CheckFailed(Exception):
    """A question stayed open; the message is the warning that says why."""


def _not_compared(reason: str) -> _CheckFailed:
    return _CheckFailed(
        f"HCAD's property file could not be compared with the published one: {reason}"
    )


def _not_checked(reason: str) -> _CheckFailed:
    return _CheckFailed(f"HCAD's property file could not be checked: {reason}")


def run_source_check(*, origin: str) -> ImportOperation:
    """Compare HCAD's files with the published ones and record the result, changing no data.

    Raises ``WriterConflict``, and records a failed operation, while another operation holds the
    county writer.
    """
    # An open operation holds the county writer, so HCAD is asked before it opens.
    warnings = _find_warnings()
    for warning in warnings:
        logger.warning(warning)
    with audited_operation("harris", "source_check", origin=origin) as operation:
        operation.warnings.extend(warnings)
    return operation


def _find_warnings() -> list[str]:
    # Only these two columns: a candidate's evidence can hold over 100 MB.
    published = (
        ImportCandidate.objects.filter(county="harris", state=CandidateState.PUBLISHED)
        .values("property_source_year", "sources")
        .first()
    )
    if published is None:
        return []
    year = published["property_source_year"]
    if year is None:
        return [str(_not_compared("the published source year is not recorded"))]

    newer = next_year = None
    failures = []
    try:
        newer = _newer_file(year, published["sources"])
    except _CheckFailed as exc:
        failures.append(str(exc))
    try:
        next_year = _next_year(year)
    except _CheckFailed as exc:
        failures.append(str(exc))
    # An operator told of both would load two years, one after the other.
    found = next_year or newer
    return [found, *failures] if found else failures


def _newer_file(year: int, sources: Iterable[Mapping[str, Any]]) -> str | None:
    """Say that HCAD's own file for the published ``year`` is not the one that was published."""
    source_id = HcadSourceId.REAL_ACCOUNT_OWNER
    # An import's own sources come before the ones it inherited, so the first is the published one.
    archive = next(
        (
            Path(source["path"])
            for source in sources
            if source.get("source_id") == source_id.value
            and source["path"].lower().endswith(".zip")
        ),
        None,
    )
    if archive is None:
        raise _not_compared(f"no zip is recorded for the published {year} values")
    try:
        kept = archive.stat()
    except OSError as exc:
        raise _not_compared(
            f"the zip of the published {year} values cannot be read: {exc}"
        ) from exc

    file, answer = _ask(source_id, year)
    if answer.status_code != 200:
        raise _not_checked(f"HCAD answered {answer.status_code} for {file}")
    size = DownloadManager.parse_content_length(answer.headers.get("Content-Length"))
    modified = DownloadManager.parse_last_modified(answer.headers.get("Last-Modified"))
    if not size or modified is None:
        header = "Last-Modified" if size else "Content-Length"
        raise _not_checked(f"HCAD's answer for {file} has no usable {header}")
    # A zip placed by hand is later than HCAD's, so only a later date on HCAD's side counts.
    if size == kept.st_size and modified - kept.st_mtime <= 1:
        return None
    return (
        f"HCAD has posted a newer {year} property file, dated "
        f"{datetime.fromtimestamp(modified, HOUSTON):%Y-%m-%d}. The published property values come "
        f"from an older one. Prepare a candidate: {_prepare(year)}. Then apply it in Django admin."
    )


def _next_year(published_year: int) -> str | None:
    """Say that HCAD has posted what a full import of the year after ``published_year`` needs."""
    year = published_year + 1
    # Until April, HCAD's own timeline calls the year's values pending.
    if timezone.now().astimezone(HOUSTON).date() < date(year, 4, 1):
        return None
    for source_id in _NEW_YEAR_SOURCES:
        file, answer = _ask(source_id, year)
        if answer.status_code == 404:
            return None
        if answer.status_code != 200:
            raise _not_checked(f"HCAD answered {answer.status_code} for {file}")
    return (
        f"HCAD has posted property values for {year}. The published ones are for "
        f"{published_year}. Prepare a candidate: {_prepare(year)}. Then review and apply it in "
        "Django admin."
    )


def _prepare(year: int) -> str:
    return f"python manage.py etl_pipeline run --year {year} --prepare-only"


def _ask(source_id: HcadSourceId, year: int) -> tuple[str, requests.Response]:
    """Ask HCAD once about ``year``'s own file; return what to call it, and the answer."""
    source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id)
    file = f"{year} {source.filename}"
    try:
        return file, requests.head(
            source.get_url(year),
            timeout=15,
            allow_redirects=True,
            verify=ETLConfig.from_env().download.verify_ssl,
        )
    except requests.RequestException as exc:
        raise _not_checked(f"the request for {file} failed: {exc}") from exc
