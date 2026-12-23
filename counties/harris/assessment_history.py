from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NamedTuple

from django.db import transaction
from django.db.models import Count

from counties.common.tax_models import AssessmentHistory
from counties.harris.etl_pipeline.row_reader import iter_dict_rows
from counties.harris.replacement_guard import check_replacement
from counties.harris.source_catalog import (
    DEFAULT_HCAD_SOURCE_CATALOG,
    REAL_ACCT_MEMBER_PATH,
    HcadSourceId,
)

REAL_ACCT_REQUIRED = ("acct", "assessed_val")
HEARING_REQUIRED = ("acct", "Final_Appraised_Value", "Final_Market_Value")


# The hearing member path relative to a year root.
HEARING_MEMBER = DEFAULT_HCAD_SOURCE_CATALOG.member_path(
    HcadSourceId.HEARING_FILES, "arb_hearings_real.txt"
)


def _parse_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).strip().replace(",", "").replace("$", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


class HearingValues(NamedTuple):
    """One account's values after its hearing; ``None`` where the file has none."""

    market: Decimal | None
    #: After any cap, as HCAD's appraised values are.
    appraised: Decimal | None


_NO_HEARING = HearingValues(None, None)


@dataclass
class HistoryImportCounts:
    years_processed: int = 0
    records_loaded: int = 0
    tax_year_counts: dict[int, int] = field(default_factory=dict)
    source_years: set[int] = field(default_factory=set)


class SourceYearError(RuntimeError):
    """A year's real-account file holds only other years' rows."""


class AssessmentHistoryImporter:
    """Import year-aware assessed value history from HCAD snapshots.

    A row that carries another year than the one being loaded is never loaded; a row that
    carries no year belongs to the year being loaded. ``warnings`` receives a message for each
    file whose rows are partly skipped and each hearing file with no rows for its year. The
    caller's own list keeps them when a later year fails the import.
    """

    def __init__(self, *, batch_size: int = 5000, warnings: list[str] | None = None):
        self.batch_size = batch_size
        self.warnings = [] if warnings is None else warnings
        self.counts = HistoryImportCounts()

    def import_years(self, years: list[int], extract_root: Path) -> HistoryImportCounts:
        """Replace each given year's rows, all of the years or none; other years stay as they are."""
        counts = self.counts = HistoryImportCounts()

        with transaction.atomic():
            # county="harris": this importer reads HCAD snapshots only. AssessmentHistory
            # is now a shared table (see wayfinder ticket #9) — an unscoped delete here
            # would also wipe Brazos's rows for the same tax years.
            existing = AssessmentHistory.objects.filter(tax_year__in=years, county="harris")
            replacing = dict(existing.order_by().values_list("tax_year").annotate(rows=Count("id")))
            existing.delete()

            for year in years:
                year_root = extract_root / str(year)
                loaded = self.import_year(year, year_root)
                # Raising here rolls the delete back along with the partial load.
                check_replacement(
                    f"Harris AssessmentHistory {year}",
                    replacing=replacing.get(year, 0),
                    staged=loaded,
                )
                counts.tax_year_counts[year] = loaded
                counts.records_loaded += loaded
                counts.years_processed += 1

        return counts

    def import_year(self, year: int, year_root: Path) -> int:
        real_acct_path = year_root / REAL_ACCT_MEMBER_PATH
        hearing_path = year_root / HEARING_MEMBER

        if not real_acct_path.exists():
            raise FileNotFoundError(f"Missing real account file for {year}: {real_acct_path}")

        hearing_values = self._load_hearing_values(hearing_path, year)
        skipped: Counter[int] = Counter()
        in_real_accounts = 0
        loaded = 0
        batch: list[AssessmentHistory] = []

        for account_number, row in self._iter_year_rows(
            real_acct_path, REAL_ACCT_REQUIRED, "yr", year, skipped
        ):
            in_real_accounts += 1
            hearing = hearing_values.pop(account_number, _NO_HEARING)
            batch.append(self._build_history_from_real_acct(account_number, row, year, hearing))

            if len(batch) >= self.batch_size:
                AssessmentHistory.objects.bulk_create(batch, batch_size=self.batch_size)
                loaded += len(batch)
                batch.clear()

        if skipped and not in_real_accounts:
            raise SourceYearError(f"{_no_rows_message(real_acct_path, year, skipped)}.")
        self._warn_of_skipped_rows(real_acct_path, year, skipped)

        for account_number, hearing in hearing_values.items():
            batch.append(self._build_history_from_hearing_only(account_number, year, hearing))
            if len(batch) >= self.batch_size:
                AssessmentHistory.objects.bulk_create(batch, batch_size=self.batch_size)
                loaded += len(batch)
                batch.clear()

        if batch:
            AssessmentHistory.objects.bulk_create(batch, batch_size=self.batch_size)
            loaded += len(batch)

        return loaded

    def _iter_year_rows(
        self,
        path: Path,
        required: tuple[str, ...],
        year_column: str,
        year: int,
        skipped: Counter[int],
    ) -> Iterator[tuple[str, dict[str, str]]]:
        """Yield each account and row for ``year``, counting other years' rows in ``skipped``."""
        for row in iter_dict_rows(path, required):
            account_number = str(row.get("acct", "")).strip()
            if not account_number:
                continue
            row_year = _parse_int(row.get(year_column))
            if row_year:
                self.counts.source_years.add(row_year)
                if row_year != year:
                    skipped[row_year] += 1
                    continue
            yield account_number, row

    def _load_hearing_values(self, path: Path, year: int) -> dict[str, HearingValues]:
        """Return the final hearing values of each account with a hearing in ``year``."""
        if not path.exists():
            return {}
        skipped: Counter[int] = Counter()
        values = {
            account_number: HearingValues(
                market=_parse_decimal(row.get("Final_Market_Value")),
                appraised=_parse_decimal(row.get("Final_Appraised_Value")),
            )
            for account_number, row in self._iter_year_rows(
                path, HEARING_REQUIRED, "Tax_Year", year, skipped
            )
        }
        if values:
            self._warn_of_skipped_rows(path, year, skipped)
        else:
            self.warnings.append(
                f"{_no_rows_message(path, year, skipped)}; "
                "importing the year without hearing values"
            )
        return values

    def _warn_of_skipped_rows(self, path: Path, year: int, skipped: Counter[int]) -> None:
        if skipped:
            self.warnings.append(
                f"{path.name} for {year}: skipped {skipped.total():,} row(s) for another year "
                f"({_year_list(skipped)})"
            )

    def _build_history_from_real_acct(
        self,
        account_number: str,
        row: dict[str, str],
        year: int,
        hearing: HearingValues,
    ) -> AssessmentHistory:
        """A hearing's final values replace the certified ones, wherever it has them.

        ``assessed_value`` is market value for Harris: ``assessed_val`` equals ``tot_mkt_val``
        on 99% of the 2026 real-account rows, so a hearing's final market value replaces it.
        """
        certified_value = _parse_decimal(row.get("assessed_val"))
        certified_appraised = _parse_decimal(row.get("tot_appr_val"))

        return AssessmentHistory(
            account_number=account_number,
            tax_year=year,
            assessed_value=hearing.market if hearing.market is not None else certified_value,
            appraised_value=(
                hearing.appraised if hearing.appraised is not None else certified_appraised
            ),
            market_value=_parse_decimal(row.get("tot_mkt_val")),
            prior_appraised_value=_parse_decimal(row.get("prior_tot_appr_val")),
            prior_market_value=_parse_decimal(row.get("prior_tot_mkt_val")),
            new_construction_value=_parse_decimal(row.get("new_construction_val")),
            cap_account=str(row.get("Cap_acct", "") or "").strip(),
        )

    def _build_history_from_hearing_only(
        self, account_number: str, year: int, hearing: HearingValues
    ) -> AssessmentHistory:
        return AssessmentHistory(
            account_number=account_number,
            tax_year=year,
            assessed_value=hearing.market,
            appraised_value=hearing.appraised,
        )


def _year_list(years: Counter[int]) -> str:
    return ", ".join(str(year) for year in sorted(years))


def _no_rows_message(path: Path, year: int, skipped: Counter[int]) -> str:
    only = f", only for {_year_list(skipped)}" if skipped else ""
    return f"{path.name} for {year} has no rows for {year}{only}"
