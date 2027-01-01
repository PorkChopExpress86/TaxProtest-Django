"""One year of the Brazos assessment history: judge its source, and settle its rows.

``examine`` reads a year's ``APPRAISAL_ENTITY_INFO.TXT`` and answers with good rows
(``GoodYear``) or with a refusal and its reason (``RefusedYear``). ``settle`` stores that answer,
or a refusal that the import found before there was a file to read, such as a failed download.
It changes the year's rows and its coverage together, so a year has rows only while its coverage
is available. Neither prints anything: an answer carries what the operator has to read.

Field mapping, all from ``APPRAISAL_ENTITY_INFO.TXT``, read through
``parsers/pacs.py``'s ``parse_entity_info_line`` and ``ENTITY_INFO_DESCRIPTION`` (its file
name and minimum line length; the field offsets are ``ENTITY_INFO_LAYOUT``) -- verified
against two real exports of different record lengths (2022: 2,614 bytes/line;
2025: 2,750 bytes/line, cross-checked against the live-verified
``PropertyAccount.assessed_value``; see that layout's docstring for the full
evidence):

  AssessmentHistory.assessed_value  <- assessed_value   (same field already
                                        used for PropertyAccount's rollup)
  AssessmentHistory.appraised_value <- appraised_value
  AssessmentHistory.market_value    <- market_value
  AssessmentHistory.cap_account     <- "Y" if appraised_value > assessed_value
                                        else "" (a value-capping reduction
                                        was applied that year; see the
                                        layout's docstring for why this
                                        reflects the cap specifically and not
                                        an entity-specific exemption)

Deliberately NOT populated: ``prior_appraised_value``/``prior_market_value``
(HCAD carries these directly in ``real_acct.txt``; nothing in BCAD's export
does, but nothing needs them either -- ``evaluate_cap_status`` falls back to
an actual prior-year row when one exists, which multi-year loading supplies)
and ``new_construction_value`` (no verified BCAD source; the cap calculation
already defaults a missing value to $0, same as Harris when it lacks one).

APPRAISAL_ENTITY_INFO.TXT is a property-times-taxing-entity file (roughly
five to ten rows per property). A taxing unit that covers only part of a
property has only that part's market, appraised and assessed values, so a year
rolls up to one row per property by keeping the entity row that covers
the whole of it (``whole_property_rank``, shared with the certified CAD import).
All three values come from that one row, so the sanity check compares values
from a single record.

A year whose file has any row for another tax year (a blank or all-zero year
included) is recorded as unavailable coverage (``entity_info_year_mismatch``),
as is one with any line too short for the layout, or not of its file's one record
length (``entity_info_truncated``);
the year mismatch is the one recorded when a year has both. Nothing else about
the file is held to the CAD stage's whole-file strictness: historical years use
older layouts, and each year passes or fails on its own (ADR-0004, ADR-0012).
A year that fails this way, or any other way once its source was read, loses
its history rows, so a year that loaded earlier is not left showing old values
(#227). A failure to obtain the source at all (``ACQUISITION_FAILURE_CATEGORIES``)
leaves a year that is already available, and its rows, as they were. That
includes ``--skip-extract`` for a year with no extracted files (#254), or whose
extracted entity file did not come from the archive on disk (#283). It also
includes a year for which BCAD's page lists more than one certified export, as
the import never chooses between them (#325).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from counties.brazos.column_limits import Limits, fits_column, limits_by_column
from counties.brazos.models import (
    BrazosHistoricalCoverage,
    HistoricalCoverageFailure,
    HistoricalCoverageStatus,
)
from counties.brazos.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    iter_pacs_records,
    malformed_numeric_fields,
    parse_entity_info_line,
)
from counties.brazos.portal import resolve_timestamped_file
from counties.brazos.source_validation import came_from_archive
from counties.brazos.tax_units import whole_property_rank
from counties.common.import_audit import record_sources
from counties.common.import_writers import fenced_write
from counties.common.models import ImportOperation
from counties.common.tax_models import AssessmentHistory

COUNTY = "brazos"

#: Below this fraction of rolled-up properties satisfying
#: market_value >= appraised_value >= assessed_value, refuse to load a year.
#: Guards against an unverified year (this project has only checked 2022 and
#: 2025) turning out to have a different field layout -- see the module and
#: ENTITY_INFO_LAYOUT docstrings for how this was verified for those two.
MIN_SANE_ORDER_FRACTION = Decimal("0.90")

#: Failures where no source was obtained for the year: the portal listing,
#: the archive, its download, or its extraction (which failed, was never done,
#: or was of another archive). An already-available year keeps its earlier load through one of
#: these. Every other failure means the year's source was read and refused, so
#: the year becomes unavailable and loses its history rows whatever its
#: coverage was (#227).
ACQUISITION_FAILURE_CATEGORIES = frozenset(
    {
        HistoricalCoverageFailure.SOURCE_LISTING_FAILED,
        HistoricalCoverageFailure.SOURCE_UNAVAILABLE,
        HistoricalCoverageFailure.SOURCE_DOWNLOAD_FAILED,
        HistoricalCoverageFailure.SOURCE_EXTRACT_FAILED,
    }
)

#: The ENTITY_INFO values this import stores, each in the ``AssessmentHistory`` column of its name.
HISTORY_VALUE_FIELDS = ("assessed_value", "appraised_value", "market_value")

#: The numeric ENTITY_INFO fields this import reads. A malformed one is no finite number, or a
#: value that its column cannot hold, such as one too large for it. It is read as
#: None like a blank one would be, so each is counted instead of trusted. Only the
#: row kept per property is counted (the values the import writes), so
#: ``malformed_values_by_year`` is malformed values written, not in the file.
HISTORY_NUMERIC_FIELDS = frozenset({"tax_year", *HISTORY_VALUE_FIELDS})


class YearOutcome(StrEnum):
    """What one import made of a year, for a caller in Python.

    The import stores it under ``year_outcomes`` of its operation's evidence, for each year that it
    was asked for. The stored failure category does not tell the last three apart (ADR-0024).
    """

    LOADED = "loaded"
    #: BCAD's page was read, and it lists no export for the year.
    NOT_OFFERED = "not_offered"
    OFFERED_SEVERAL_TIMES = "offered_several_times"
    #: Every other ending, also for a year that kept its earlier rows or that was never reached.
    FAILED = "failed"


@dataclass(frozen=True)
class YearRollup:
    """One property's history values for a year, all taken from the one entity
    row that covers the whole property."""

    account_number: str
    assessed_value: Decimal | None
    appraised_value: Decimal | None
    market_value: Decimal | None
    #: Malformed source values (see ``HISTORY_NUMERIC_FIELDS``), which were read as None.
    malformed_values: int = 0

    @property
    def cap_account(self) -> str:
        if self.appraised_value is not None and self.assessed_value is not None:
            if self.appraised_value > self.assessed_value:
                return "Y"
        return ""

    @property
    def is_sanely_ordered(self) -> bool:
        """market >= appraised >= assessed, or vacuously true if any is missing."""
        market, appraised, assessed = self.market_value, self.appraised_value, self.assessed_value
        if market is None or appraised is None or assessed is None:
            return True
        return market >= appraised >= assessed


class Line(NamedTuple):
    """A line for the operator to read."""

    text: str
    is_warning: bool = False


@dataclass(frozen=True)
class GoodYear:
    """A year whose source passed every check, with its rows."""

    tax_year: int
    rollups: list[YearRollup]
    #: To print before the year is settled.
    lines: tuple[Line, ...]


@dataclass(frozen=True)
class RefusedYear:
    """A year without good rows: what is stored about it, and what the operator reads."""

    tax_year: int
    failure: HistoricalCoverageFailure
    #: The sentence to print once the year is settled. It is stored nowhere.
    message: str
    #: To print before the year is settled.
    lines: tuple[Line, ...] = ()
    outcome: YearOutcome = YearOutcome.FAILED


@dataclass(frozen=True)
class _EntityInfoRollup:
    """One year's rollup and the entity rows it had to reject."""

    rollups: list[YearRollup]
    #: Rows whose tax year is not the requested year, a blank or all-zero year included.
    year_mismatch: int
    #: Lines shorter than ``ENTITY_INFO_DESCRIPTION.minimum_length``, or whose length is not
    #: the one the file's records have.
    truncated: int
    #: Where the file's first rejected row or line is, if it has one.
    first_rejected_line: int | None
    #: Rows left out because their property is not one of the accounts in scope.
    skipped_unscoped: int

    @property
    def rejection_category(self) -> HistoricalCoverageFailure | None:
        """The unavailable-coverage category a rejected row earns its year, if any."""
        if self.year_mismatch:
            return HistoricalCoverageFailure.ENTITY_INFO_YEAR_MISMATCH
        if self.truncated:
            return HistoricalCoverageFailure.ENTITY_INFO_TRUNCATED
        return None


# ---------------------------------------------------------------------- examine


def examine(
    operation: ImportOperation,
    tax_year: int,
    archive: Path,
    extract_dir: Path,
    *,
    extracted_earlier: bool,
    source_url: str | None,
    accounts: set[str] | None,
    dry_run: bool,
) -> GoodYear | RefusedYear:
    """Read the year's entity file under ``extract_dir``, and judge it.

    ``extracted_earlier`` says that another import extracted the files, so the entity file must
    be traced to ``archive`` first. ``source_url`` is where ``archive`` is known to come from.
    ``accounts`` limits the rows to these properties, and ``None`` takes every one.

    ``operation`` records the sources once the file is traced, before its rows are read, and
    then what was counted in them, for a refused year too. A dry run records nothing, because
    retention protects recorded sources.

    Only an ``OSError`` or ``UnicodeError`` of the files refuses the year. Any other error is
    raised: it says nothing about the source.
    """
    try:
        entity_info_path = resolve_timestamped_file(
            extract_dir, ENTITY_INFO_DESCRIPTION.filename, warn_on_missing=False
        )
        if entity_info_path is None:
            return RefusedYear(
                tax_year,
                HistoricalCoverageFailure.ENTITY_INFO_MISSING,
                f"  entity information unavailable for {tax_year}; continuing",
            )
        if extracted_earlier and not came_from_archive(entity_info_path, archive):
            # The archive on disk was not extracted, so its rows are as unread as
            # those of one never extracted (#254), and it is no source of this file.
            return RefusedYear(
                tax_year,
                HistoricalCoverageFailure.SOURCE_UNAVAILABLE,
                f"  the files extracted for {tax_year} did not come from "
                f"{archive.name}; run again without --skip-extract to load that "
                "archive; continuing",
            )
        if not dry_run:
            record_sources(
                operation,
                [archive, entity_info_path],
                source_year=tax_year,
                target_year=tax_year,
                source_url=source_url,
            )
        rollup = _roll_up(entity_info_path, tax_year, accounts)
    except (OSError, UnicodeError) as exc:
        return RefusedYear(
            tax_year,
            HistoricalCoverageFailure.ENTITY_INFO_READ_FAILED,
            f"  entity information could not be read for {tax_year}: {exc}; continuing",
        )

    rollups = rollup.rollups
    malformed = sum(r.malformed_values for r in rollups)
    if not dry_run:
        operation.evidence.setdefault("entity_info_rejections_by_year", {})[str(tax_year)] = {
            "year_mismatch": rollup.year_mismatch,
            "truncated": rollup.truncated,
        }
        operation.evidence.setdefault("malformed_values_by_year", {})[str(tax_year)] = malformed

    lines = []
    if accounts is not None:
        lines.append(
            Line(
                f"  scoped to already-ingested accounts: kept {len(rollups):,}, "
                f"skipped {rollup.skipped_unscoped:,} not in PropertyAccount"
            )
        )
    if malformed:
        lines.append(Line(f"  {malformed:,} malformed numeric values read as empty", True))
    if rollup.rejection_category is not None:
        return RefusedYear(
            tax_year,
            rollup.rejection_category,
            f"  entity information for {tax_year} has "
            f"{rollup.year_mismatch:,} wrong-year row(s) and "
            f"{rollup.truncated:,} wrong-length line(s), the first on "
            f"line {rollup.first_rejected_line:,}; continuing",
            tuple(lines),
        )
    checked, reason = _check_values(tax_year, rollups)
    if checked is not None:
        lines.append(checked)
    if reason is not None:
        return RefusedYear(
            tax_year,
            HistoricalCoverageFailure.ENTITY_INFO_PREFLIGHT_FAILED,
            f"  entity preflight failed for {tax_year}: {reason}; continuing",
            tuple(lines),
        )
    lines.append(Line(f"  rolled up {len(rollups):,} properties for {tax_year}"))
    return GoodYear(tax_year, rollups, tuple(lines))


def _roll_up(entity_info_path: Path, tax_year: int, accounts: set[str] | None) -> _EntityInfoRollup:
    kept: dict[str, YearRollup] = {}
    kept_ranks: dict[str, tuple[bool, int, Decimal]] = {}
    mismatched = 0
    truncated = 0
    first_rejected_line = None
    skipped_unscoped = 0
    limits = limits_by_column(AssessmentHistory)

    for record in iter_pacs_records(entity_info_path):
        line = record.text
        if not record.is_whole or len(line) < ENTITY_INFO_DESCRIPTION.minimum_length:
            truncated += 1
            first_rejected_line = first_rejected_line or record.line_number
            continue
        fields = parse_entity_info_line(line)
        # A blank or all-zero year parses to None, which is not the requested year either.
        if fields.get("tax_year") != tax_year:
            mismatched += 1
            first_rejected_line = first_rejected_line or record.line_number
            continue

        prop_id = fields["prop_id"]
        if not prop_id:
            continue
        if accounts is not None and prop_id not in accounts:
            skipped_unscoped += 1
            continue
        assessed_value = _storable(fields["assessed_value"], limits["assessed_value"])
        rank = whole_property_rank(fields["tax_unit_code"], assessed_value)
        if prop_id in kept_ranks and rank <= kept_ranks[prop_id]:
            continue

        values = {name: _storable(fields[name], limits[name]) for name in HISTORY_VALUE_FIELDS}
        # A set, because a text such as "NaN" is in both.
        malformed = HISTORY_NUMERIC_FIELDS.intersection(
            malformed_numeric_fields(line, ENTITY_INFO_DESCRIPTION.layout)
        ) | {name for name, value in values.items() if value is None and fields[name] is not None}
        kept_ranks[prop_id] = rank
        kept[prop_id] = YearRollup(
            account_number=prop_id, **values, malformed_values=len(malformed)
        )

    return _EntityInfoRollup(
        list(kept.values()),
        year_mismatch=mismatched,
        truncated=truncated,
        first_rejected_line=first_rejected_line,
        skipped_unscoped=skipped_unscoped,
    )


def _storable(value: Decimal | None, limits: Limits) -> Decimal | None:
    """``value``, or ``None`` for one that the column with these ``limits`` cannot hold.

    That includes the NaN and the infinities that ``Decimal`` reads from a text such as "NaN".
    Comparing a NaN raises, so they are told apart first.
    """
    if value is None or not value.is_finite() or not fits_column(value, limits):
        return None
    return value


def _check_values(tax_year: int, rollups: list[YearRollup]) -> tuple[Line | None, str | None]:
    """Check that the values are in a possible order: what it found, and why it refuses the year."""
    if not rollups:
        return None, "The file has no row of a property to load"
    # A row with a malformed value is checkable and fails: otherwise a year
    # that parses mostly to None would pass on its few readable rows.
    checkable = [r for r in rollups if r.market_value is not None or r.malformed_values]
    if not checkable:
        return None, (
            f"No rows for tax_year {tax_year} had a market_value -- refusing to "
            "trust this year's field layout. Confirm APPRAISAL_ENTITY_INFO.TXT "
            "for this year matches the offsets documented in parsers/pacs.py's "
            "ENTITY_INFO_LAYOUT before retrying"
        )
    sane = sum(1 for r in checkable if r.is_sanely_ordered and not r.malformed_values)
    fraction = Decimal(sane) / Decimal(len(checkable))
    checked = Line(
        f"  sanity check: {sane:,}/{len(checkable):,} properties satisfy "
        f"market >= appraised >= assessed ({fraction:.1%})"
    )
    if fraction >= MIN_SANE_ORDER_FRACTION:
        return checked, None
    return checked, (
        f"Only {fraction:.1%} of tax_year {tax_year} rows have readable values that satisfy "
        f"market >= appraised >= assessed (need >= {MIN_SANE_ORDER_FRACTION:.0%}). "
        "This year's export likely uses a different record layout than the "
        "ones verified in ENTITY_INFO_LAYOUT's docstring -- refusing to load "
        "it rather than write unreliable values. Re-verify the byte offsets "
        "against this year's real export before retrying"
    )


# ----------------------------------------------------------------------- settle


def expect_years(operation: ImportOperation, years: Iterable[int]) -> None:
    """Store each of ``years`` as failed, until ``settle`` stores what became of it."""
    operation.evidence["year_outcomes"] = {str(year): YearOutcome.FAILED.value for year in years}


def _record_outcome(operation: ImportOperation, tax_year: int, outcome: YearOutcome) -> None:
    operation.evidence.setdefault("year_outcomes", {})[str(tax_year)] = outcome.value


def settle(operation: ImportOperation, answer: GoodYear | RefusedYear, *, dry_run: bool) -> None:
    """Store what was found for a year: its rows and its coverage, by one rule.

    A good year's rows replace the earlier ones. A refused year loses its rows and becomes
    unavailable, except that a year that is available stays as it is when its source could not
    be obtained (``ACQUISITION_FAILURE_CATEGORIES``). Its ``YearOutcome`` is stored on the operation
    too. A dry run only warns of a refusal.

    Never call it inside a ``try`` that turns errors into refusals: a good year that could not
    be written would lose its earlier rows.
    """
    if isinstance(answer, GoodYear):
        if not dry_run:
            _store(operation, answer)
    elif dry_run:
        operation.warnings.append(f"History {answer.tax_year}: {answer.failure.value} (dry run)")
    else:
        _refuse(operation, answer)


def _store(operation: ImportOperation, year: GoodYear) -> None:
    with fenced_write():
        # The shared table remains county scoped; each qualified year
        # commits independently so an old layout cannot block newer data.
        AssessmentHistory.objects.filter(tax_year=year.tax_year, county=COUNTY).delete()
        AssessmentHistory.objects.bulk_create(
            [
                AssessmentHistory(
                    account_number=r.account_number,
                    tax_year=year.tax_year,
                    county=COUNTY,
                    assessed_value=r.assessed_value,
                    appraised_value=r.appraised_value,
                    market_value=r.market_value,
                    cap_account=r.cap_account,
                )
                for r in year.rollups
            ],
            batch_size=5000,
        )
        BrazosHistoricalCoverage.objects.update_or_create(
            tax_year=year.tax_year,
            defaults={"status": HistoricalCoverageStatus.AVAILABLE, "failure_category": ""},
        )
    # Only now are they committed.
    operation.evidence.update(committed=True)
    _record_outcome(operation, year.tax_year, YearOutcome.LOADED)
    operation.evidence.setdefault("rows_by_year", {})[str(year.tax_year)] = len(year.rollups)


def _refuse(operation: ImportOperation, refused: RefusedYear) -> None:
    tax_year = refused.tax_year
    # The stored category, exactly as earlier imports wrote it (ADR-0024).
    failure_category = refused.failure.value
    with fenced_write():
        if refused.failure in ACQUISITION_FAILURE_CATEGORIES:
            kept = BrazosHistoricalCoverage.objects.filter(
                tax_year=tax_year, status=HistoricalCoverageStatus.AVAILABLE
            ).exists()
        else:
            kept = False
            AssessmentHistory.objects.filter(tax_year=tax_year, county=COUNTY).delete()
        if not kept:
            BrazosHistoricalCoverage.objects.update_or_create(
                tax_year=tax_year,
                defaults={
                    "status": HistoricalCoverageStatus.UNAVAILABLE,
                    "failure_category": failure_category,
                },
            )
    _record_outcome(operation, tax_year, refused.outcome)
    if kept:
        # No newer source was read, so the year's earlier qualified load stands.
        operation.warnings.append(f"History {tax_year}: {failure_category} (kept the earlier load)")
        return
    operation.warnings.append(f"History {tax_year}: {failure_category}")
    operation.evidence.setdefault("unavailable_years", {})[str(tax_year)] = failure_category
