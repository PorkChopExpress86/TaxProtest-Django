"""The BCAD source check: does BCAD offer other Brazoria files than the published ones?

It reads BCAD's downloads page and pCloud metadata, compares offered certified rolls,
the current parcel layer and tax-rate workbooks with the published/retained files, and
loads nothing. Findings are stored as the warnings of an Import operation.
"""

from __future__ import annotations

import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from django.core.management.base import CommandError

from counties.brazoria.models import BrazoriaPropertySnapshot, SnapshotOutcome
from counties.brazoria.portal import (
    DOWNLOAD_PAGE_URL,
    USER_AGENT,
    offered_certified_rolls,
    offered_parcel_layer,
    offered_rate_workbooks,
    preferred_certified_rolls,
    select_rate_workbook,
)
from counties.common.import_audit import audited_operation
from counties.common.import_states import CandidateState
from counties.common.models import ImportCandidate, ImportOperation

logger = logging.getLogger("brazoria_cad")
TEXAS = ZoneInfo("America/Chicago")
CERTIFIED_EXPORT = "certified roll"
PARCEL_LAYER = "parcel layer"
TAX_RATES = "tax-rate workbook"


class _CheckFailed(Exception):
    """A question stayed open; the message is the warning that says why."""


def _not_checked(name: str, reason: str) -> _CheckFailed:
    return _CheckFailed(f"BCAD's {name} could not be checked: {reason}")


def _not_compared(file: str, reason: str) -> _CheckFailed:
    return _CheckFailed(f"BCAD's {file} could not be compared with the published one: {reason}")


def run_source_check(*, origin: str) -> ImportOperation:
    """Compare BCAD's files with the published ones and record the result, changing no data."""
    warnings = _find_warnings()
    for warning in warnings:
        logger.warning(warning)
    with audited_operation("brazoria", "source_check", origin=origin) as operation:
        operation.warnings.extend(warnings)
    return operation


def _fetch_offered() -> tuple[dict, object, dict[int, list[str]]]:
    try:
        page = requests.get(DOWNLOAD_PAGE_URL, headers={"User-Agent": USER_AGENT}, timeout=20)
        page.raise_for_status()
    except requests.RequestException as exc:
        raise _not_checked("downloads page", f"the request failed: {exc}") from exc
    rolls = offered_certified_rolls(page.text, DOWNLOAD_PAGE_URL)
    parcel = offered_parcel_layer(page.text, DOWNLOAD_PAGE_URL)
    rates = offered_rate_workbooks()
    return rolls, parcel, rates


def _modified(file) -> datetime:
    try:
        return parsedate_to_datetime(file.modified)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _not_checked(file.name, "the pCloud listing has no usable modified date") from exc


def _find_warnings() -> list[str]:
    snapshot = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
    if snapshot is None:
        return []
    published = snapshot.tax_year
    failures: list[str] = []
    warnings: list[str] = []
    rolls = parcel = rates = None
    try:
        rolls, parcel, rates = _fetch_offered()
    except _CheckFailed as exc:
        failures.append(str(exc))
    except (CommandError, requests.RequestException) as exc:
        failures.append(str(_not_checked("public downloads", str(exc))))

    kept = _kept_archives()

    if rolls:
        newer_years = sorted(year for year in rolls if year > published)
        if newer_years:
            newest = newer_years[-1]
            newest_files = preferred_certified_rolls(rolls[newest])
            names = ", ".join(file.identity for file in newest_files)
            warnings.append(
                f"BCAD has posted the {newest} certified roll ({names}). The published data "
                f"is for {published}. {_load_with(newest)}"
            )
        files = preferred_certified_rolls(rolls.get(published) or [])
        if len(files) > 1:
            failures.append(
                str(
                    _not_checked(
                        f"{published} {CERTIFIED_EXPORT}",
                        "BCAD lists more than one full certified roll: "
                        + ", ".join(file.identity for file in files),
                    )
                )
            )
        elif len(files) == 1:
            other = _compare_metadata(
                CERTIFIED_EXPORT, published, kept.get("cad"), files[0], failures
            )
            if other:
                warnings.append(other)

    if parcel is not None:
        if snapshot.outcome == SnapshotOutcome.PARTIAL:
            warnings.append(
                f"BCAD now offers a current parcel layer for {published}. {_load_with(published)}"
            )
        else:
            other = _compare_metadata(PARCEL_LAYER, published, kept.get("gis"), parcel, failures)
            if other:
                warnings.append(other)

    if rates:
        newer_rate_years = sorted(year for year in rates if year > published)
        if newer_rate_years:
            newest_rate = newer_rate_years[-1]
            warnings.append(
                f"BCAD has posted the {newest_rate} tax-rate workbook. The published data is "
                f"for {published}. Run import_brazoria_tax_rates --year {newest_rate}."
            )
        if published in rates:
            try:
                url, _ = select_rate_workbook(rates, published)
                other = _compare_workbook(published, kept.get("rates"), url, failures)
                if other:
                    warnings.append(other)
            except CommandError as exc:
                failures.append(str(_not_checked(f"{published} {TAX_RATES}", str(exc))))
    return [*warnings, *failures]


def _compare_metadata(
    kind: str, year: int, kept: Path | None, offered, failures: list[str]
) -> str | None:
    label = f"{year} {kind}"
    if kept is None:
        failures.append(str(_not_compared(label, "no zip is recorded for it")))
        return None
    try:
        stat = kept.stat()
    except OSError as exc:
        failures.append(str(_not_compared(label, f"the kept zip cannot be read: {exc}")))
        return None
    try:
        posted = _modified(offered)
    except _CheckFailed as exc:
        failures.append(str(exc))
        return None
    if offered.size == stat.st_size and posted.timestamp() - stat.st_mtime <= 1:
        return None
    when = posted.astimezone(TEXAS)
    if kind == PARCEL_LAYER:
        return f"BCAD has posted another current parcel layer, dated {when:%Y-%m-%d}."
    return f"BCAD has posted another {label}, dated {when:%Y-%m-%d}. {_load_with(year)}"


def _compare_workbook(year: int, kept: Path | None, url: str, failures: list[str]) -> str | None:
    label = f"{year} {TAX_RATES}"
    if kept is None:
        failures.append(str(_not_compared(label, "no workbook is recorded for it")))
        return None
    try:
        stat = kept.stat()
    except OSError as exc:
        failures.append(str(_not_compared(label, f"the kept workbook cannot be read: {exc}")))
        return None
    try:
        response = requests.head(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        response.raise_for_status()
    except requests.RequestException as exc:
        failures.append(str(_not_checked(label, f"the request for {url} failed: {exc}")))
        return None
    length = response.headers.get("Content-Length", "")
    if length.isdecimal() and int(length) != stat.st_size:
        return (
            f"BCAD has posted another {label}. Run import_brazoria_tax_rates --year {year} --force."
        )
    return None


def _load_with(year: int) -> str:
    return (
        f"Load it with: python manage.py refresh_brazoria_annual --year {year} --force. It "
        "publishes at once unless it is held for review."
    )


def _kept_archives() -> dict[str, Path]:
    sources = (
        ImportCandidate.objects.filter(county="brazoria", state=CandidateState.PUBLISHED)
        .values_list("sources", flat=True)
        .first()
    )
    kept: dict[str, Path] = {}
    for source in sources or ():
        path = Path(source["path"])
        if path.suffix.lower() == ".zip":
            kept.setdefault(source.get("stage", ""), path)
    rates_operation = (
        ImportOperation.objects.filter(county="brazoria", intent="tax_rates")
        .order_by("-started_at")
        .first()
    )
    for source in (rates_operation.evidence.get("sources") or []) if rates_operation else []:
        path = Path(source["path"])
        if path.suffix.lower() in {".xlsx", ".xls"}:
            kept.setdefault("rates", path)
    return kept
