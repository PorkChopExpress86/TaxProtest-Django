"""The steps of the Harris first load. ``counties.common.first_load`` runs them (ADR-0030)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime

from django.core.management import call_command
from django.core.management.base import CommandError, OutputWrapper
from django.db.models import Q

from counties.common.first_load import NOT_LOADED, FirstLoadCounty, Part, PartState, Step
from counties.common.import_audit import interruption_behind
from counties.common.import_disposition import ImportDispositionKind, disposition_for
from counties.common.import_states import CandidateState
from counties.common.import_writers import WriterConflict
from counties.common.models import ImportCandidate, ImportOperation
from counties.common.tax_models import (
    AssessmentHistory,
    PropertyJurisdictionExemption,
    TaxUnitRate,
)
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisImportPlan,
    HarrisImportRequest,
    run_harris_import,
)
from counties.harris.hcad_files import HcadFileNotOffered
from counties.harris.models import PropertyRecord
from counties.harris.readiness import published_year, report_pool_reached
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

ACTOR = "first load"
#: Assessment history covers the published year and the four before it, as the pages show.
HISTORY_YEARS = 5

HOMES, MAP_DATA = "homes", "map_data"
EXEMPTIONS, TAX_RATES = "exemptions", "tax_rates"
HISTORY = "history"
# The keys of the steps. The homes step has the name of its first part.
RATES_STEP = "rates"

NOT_ADOPTED = "The HCAD file has no adopted rate for this year yet"
HEARINGS_LOST = (
    "Loaded without hearing values, because its hearing file could not be downloaded or read; if "
    "HCAD has withdrawn that file, see run_first_load in docs/guides/import-facts/harris.md"
)
YEAR_UNKNOWN = (
    "The tax year of the published homes is not known. Import them again with import_all_data, "
    "then start this command again"
)


def _has_published_homes() -> bool:
    return (
        PropertyRecord.objects.exists()
        or ImportCandidate.objects.filter(county="harris", state=CandidateState.PUBLISHED).exists()
    )


def _parts(since: datetime | None) -> list[Part]:
    def part(key: str, name: str, step: str, loaded: bool, **more) -> Part:
        state = PartState.LOADED if loaded else PartState.MISSING
        return Part(key, name, step, state, **{"reason": "" if loaded else NOT_LOADED, **more})

    homes = PropertyRecord.objects.queryable().exists()
    year = published_year()
    found = [
        part(HOMES, "Homes", HOMES, homes, year=year),
        # The pages have comparables and a protest report only when enough homes have map data.
        part(MAP_DATA, "Map data", HOMES, report_pool_reached(), year=year),
    ]
    if not homes or year is None:
        # Loading the homes can change the published year, and the other parts are of that year.
        reason = YEAR_UNKNOWN if homes else "Waits for the homes"
        if homes and found[1].state is PartState.MISSING:
            found[1] = replace(found[1], waits=True, reason=reason)
        return found + [
            part(key, name, step, False, waits=True, reason=reason)
            for key, name, step in (
                (EXEMPTIONS, "Exemptions", RATES_STEP),
                (TAX_RATES, "Tax rates", RATES_STEP),
                (HISTORY, "Assessment history", HISTORY),
            )
        ]

    exemptions = PropertyJurisdictionExemption.objects.filter(
        county="harris", tax_year=year
    ).exists()
    rates = part(
        TAX_RATES,
        f"Tax rates of {year}",
        RATES_STEP,
        TaxUnitRate.objects.filter(
            county="harris", tax_year=year, adopted_rate__isnull=False
        ).exists(),
        year=year,
    )
    if rates.state is PartState.MISSING and exemptions and _rates_import_committed(year, since):
        rates = replace(rates, state=PartState.NOT_OFFERED, reason=NOT_ADOPTED)
    found += [
        part(EXEMPTIONS, f"Exemptions of {year}", RATES_STEP, exemptions, year=year),
        rates,
    ]
    for past in range(year - HISTORY_YEARS + 1, year + 1):
        history = part(
            f"{HISTORY}_{past}",
            f"Assessment history of {past}",
            HISTORY,
            _has_history(past),
            year=past,
        )
        if _hearings_lost(past):
            history = replace(history, state=PartState.MISSING, reason=HEARINGS_LOST)
        if history.state is PartState.MISSING and _history_not_offered(past, since):
            history = replace(
                history,
                state=PartState.NOT_OFFERED,
                reason=f"HCAD does not have the property file of {past}",
            )
        found.append(history)
    return found


def _rates_import_committed(year: int, since: datetime | None) -> bool:
    """Whether the year's file was loaded since then. It stores a rate only once it is adopted."""
    return (
        since is not None
        and ImportOperation.objects.filter(
            county="harris",
            intent="jurisdictions_exemptions_rates",
            started_at__gte=since,
            evidence__target_year=year,
            evidence__committed=True,
        ).exists()
    )


def _has_history(year: int) -> bool:
    return AssessmentHistory.objects.filter(county="harris", tax_year=year).exists()


def _hearings_lost(year: int) -> bool:
    """Whether the year's rows lack hearing values because its hearing file was lost.

    The import that stored them says so. A later one that loses the file too skips the year, and
    does not name it. A year that HCAD has no hearing file for is complete.
    """
    lost = "evidence__years_with_lost_hearing_file"
    newest = (
        ImportOperation.objects.filter(
            Q(evidence__rows_by_tax_year__has_key=str(year)) | Q(**{f"{lost}__contains": year}),
            county="harris",
            intent="assessment_history",
        )
        .order_by("-started_at")
        .values_list(lost, flat=True)
        .first()
    )
    return year in (newest or ()) and _has_history(year)


def _history_not_offered(year: int, since: datetime | None) -> bool:
    """Whether the newest history import that asked HCAD for ``year`` since then found no file."""
    if since is None:
        return False
    newest = (
        ImportOperation.objects.filter(
            county="harris",
            intent="assessment_history",
            started_at__gte=since,
            evidence__target_years__contains=year,
        )
        .order_by("-started_at")
        .values_list("evidence__years_not_offered", flat=True)
        .first()
    )
    return year in (newest or ())


def _load_homes(missing: Sequence[Part], out: OutputWrapper) -> None:
    """Import the homes with buildings and map data, or only the map data that homes lack."""
    scope = "full" if any(part.key == HOMES for part in missing) else "gis-only"
    result = run_harris_import(
        HarrisImportRequest(
            plan=HarrisImportPlan.from_legacy_scope(scope),
            acquisition=HarrisAcquisitionMode.FETCH_FRESH,
            actor=ACTOR,
            origin="first_load",
        )
    )
    disposition = disposition_for(result.operation_id, subject="Harris import")
    if disposition.kind is ImportDispositionKind.FAILED or disposition.incomplete:
        raise CommandError("; ".join(result.errors) or "The Harris import failed")
    if disposition.ready_homes:
        out.write(disposition.ready_homes)
    if disposition.kind is ImportDispositionKind.HELD:
        awaits_review = ImportCandidate.objects.filter(
            pk=disposition.candidate_id, state=CandidateState.AWAITING_REVIEW
        ).exists()
        raise CommandError(
            f"{disposition.notice} Approve and apply it there first: a new start without that "
            "prepares another one"
            if awaits_review
            else disposition.notice
        )


def _load_rates(missing: Sequence[Part], out: OutputWrapper) -> Iterable[Part]:
    """Load exemptions and tax rates, which one HCAD file has."""
    year = str(published_year())
    source = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.REAL_JUR_EXEMPT)
    try:
        call_command(
            *("etl_pipeline", "download", "--source", source.name, "--year", year),
            *("--exact-year", "--force-download"),
            stdout=out,
        )
    except HcadFileNotOffered as absent:
        # Rates are not posted for months (#690). Homes without exemptions have no tax totals, so
        # those stay missing. Neither keeps the history from loading.
        return [
            replace(
                part,
                state=PartState.NOT_OFFERED if part.key == TAX_RATES else PartState.MISSING,
                reason=str(absent),
            )
            for part in missing
        ]
    call_command("import_hcad_jur_exempt", "--tax-year", year, "--actor", ACTOR, stdout=out)
    return ()


def _load_history(missing: Sequence[Part], out: OutputWrapper) -> None:
    """Load the missing years. One that fails does not keep a later range from loading."""
    years = [part.year for part in missing if part.year is not None]
    failures = []
    for first, last in _ranges(years):
        try:
            call_command(
                *("import_assessment_history", "--start-year", str(first)),
                *("--end-year", str(last), "--skip-years-not-offered", "--force-download"),
                *("--actor", ACTOR),
                stdout=out,
            )
        except Exception as exc:
            if isinstance(exc, WriterConflict) or interruption_behind(exc) is not None:
                raise
            failures.append(str(exc))
    failures += [f"{year}: {HEARINGS_LOST}" for year in years if _hearings_lost(year)]
    if failures:
        raise CommandError("; ".join(failures))


def _ranges(years: Iterable[int]) -> list[tuple[int, int]]:
    """Join the years without a gap between them, as the history command takes them."""
    ranges: list[tuple[int, int]] = []
    for year in sorted(years):
        if ranges and ranges[-1][1] == year - 1:
            ranges[-1] = (ranges[-1][0], year)
        else:
            ranges.append((year, year))
    return ranges


FIRST_LOAD = FirstLoadCounty(
    slug="harris",
    steps=(
        Step(HOMES, "homes import", _load_homes),
        Step(RATES_STEP, "exemptions and tax rates import", _load_rates),
        Step(HISTORY, "assessment history import", _load_history),
    ),
    has_published_homes=_has_published_homes,
    parts=_parts,
)
