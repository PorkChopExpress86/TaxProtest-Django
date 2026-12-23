"""The Harris history check: do the published property values match the year's history?

HCAD's property values and its assessment history are loaded by separate commands, often
months apart. A report states an assessment history difference for one home. This check tells
the operator when homes that do not match are widespread, and which side to load again.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from django.db import connection

from counties.common.import_recovery import is_recovered
from counties.common.models import ImportCandidate
from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline.import_plan import HarrisImportPlan
from counties.harris.models import PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.source_catalog import HarrisImportStage

#: The share of searchable homes that may fail to match before the operator is told. Two loads
#: of the same files differ by 0.05%, and the mismatch that prompted this check was 5.2% (#319).
#: It is not the 1% of ADR-0010, which limits coverage loss.
WIDESPREAD_PERCENT = 1


@dataclass(frozen=True)
class _Comparison:
    """Every searchable home's published values against the history of one year."""

    homes: int
    unmatched: int
    properties_loaded: datetime
    history_loaded: datetime | None  # None when the year has no history rows

    @property
    def is_widespread(self) -> bool:
        return self.unmatched * 100 > self.homes * WIDESPREAD_PERCENT


def check_published_candidate(candidate: ImportCandidate) -> str | None:
    """The warning for a candidate just published, if it loaded property values."""
    plan = HarrisImportPlan.from_legacy_scope(candidate.request["plan"])
    if HarrisImportStage.PROPERTY not in plan.stages:
        return None
    return _warning(recovered=is_recovered(candidate))


def check_imported_history(years: Collection[int]) -> str | None:
    """The warning for a history import that just replaced the rows of ``years``."""
    if published_year() not in years:
        return None
    return _warning(candidate_may_wait=True)


def _warning(*, recovered: bool = False, candidate_may_wait: bool = False) -> str | None:
    """Say that homes that do not match are widespread, and how to mend it, or return ``None``.

    ``recovered`` property values were replayed from earlier files under a new load time, so
    they are the older side whatever the times say. ``candidate_may_wait`` is for a history
    import only: a publication refuses every candidate prepared before it.
    """
    year = published_year()
    compared = _compare(year) if year is not None else None
    if compared is None or not compared.is_widespread:
        return None

    homes = (
        f"{compared.unmatched:,} of {compared.homes:,} searchable homes "
        f"({compared.unmatched / compared.homes:.2%})"
    )
    load_history = (
        f"python manage.py import_assessment_history --start-year {year} --end-year {year}"
    )
    if compared.history_loaded is None:
        return (
            f"No {year} assessment history is loaded, so {homes} do not match the published "
            f"property values. Load it: {load_history}"
        )

    mismatch = (
        f"The {year} assessment history does not match the published property values for {homes}."
    )
    history_loaded = f"{compared.history_loaded:%Y-%m-%d}"
    properties_loaded = f"{compared.properties_loaded:%Y-%m-%d}"
    if not recovered and compared.history_loaded < compared.properties_loaded:
        return (
            f"{mismatch} The history was loaded first, on {history_loaded}; the property values "
            f"on {properties_loaded}. Load the history again: {load_history}"
        )

    order = (
        "The property values were restored from earlier files."
        if recovered
        else f"The property values were loaded first, on {properties_loaded}; the history on "
        f"{history_loaded}."
    )
    waiting = (
        " A candidate already waiting in Django admin can be applied instead."
        if candidate_may_wait
        else ""
    )
    return (
        f"{mismatch} {order} Loading the history again will not fix this. Publish newer property "
        f"values: python manage.py etl_pipeline run --year {year}, which publishes at once when "
        f"the candidate qualifies.{waiting}"
    )


def _compare(year: int) -> _Comparison | None:
    """Compare every searchable home with its ``year`` history row, or ``None`` without homes.

    A home with a value on one side only, or with values and no history row, does not match. One
    with no value on either side does. Harris keeps market value in the history's
    ``assessed_value`` and the value after any cap in its ``appraised_value``. One query does
    it, because the county writer is held while it runs.
    """
    searchable, parameters = (
        PropertyRecord.objects.queryable()
        .values("account_number", "assessed_value", "value", "created_at")
        .query.sql_with_params()
    )
    history = AssessmentHistory._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT count(*),
                   count(*) FILTER (
                       WHERE home.assessed_value IS DISTINCT FROM history.assessed_value
                          OR home.value IS DISTINCT FROM history.appraised_value
                   ),
                   max(home.created_at),
                   (SELECT max(created_at) FROM {history} WHERE county = 'harris' AND tax_year = %s)
            FROM ({searchable}) AS home
            LEFT JOIN {history} AS history
              ON history.account_number = home.account_number
             AND history.county = 'harris'
             AND history.tax_year = %s
            """,
            [year, *parameters, year],
        )
        homes, unmatched, properties_loaded, history_loaded = cursor.fetchone()
    return _Comparison(homes, unmatched, properties_loaded, history_loaded) if homes else None
