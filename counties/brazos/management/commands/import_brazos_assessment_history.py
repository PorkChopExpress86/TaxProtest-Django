"""Load multi-year assessed-value history for Brazos County from BCAD's
certified-data-downloads archive (issue #13).

BCAD keeps roughly a decade of past certified exports available at its
certified-data-downloads portal (``portal.BCAD_PORTAL_URL``; 2016-2025 confirmed
live as of 2026-08), each a standalone archive (``portal.certified_archive_name``)
in the same 17-file PACS format ``load_brazos_cad`` already parses for the current
year.
Unlike HCAD's ``real_acct.txt``, no file in this export carries a prior-year
value column -- there is no "diff two years" step here. Each year's own
``APPRAISAL_ENTITY_INFO.TXT`` already has that year's assessed/appraised/
market value, so this command is a per-year download-extract-parse loop, one
``AssessmentHistory`` row written directly per (property, year). The
year-to-year comparison ``evaluate_cap_status`` needs comes for free once
multiple years' rows exist in the table: it walks consecutive tax_year rows
itself (see ``counties.common.analysis.assessment_history_rows``), the same
way it already does for Harris.

Field mapping, all from ``APPRAISAL_ENTITY_INFO.TXT``, read through
``parsers/pacs.py``'s ``ENTITY_INFO_DESCRIPTION`` (its file name, parser and
minimum line length; the field offsets are ``ENTITY_INFO_LAYOUT``) -- verified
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
property has only that part's market, appraised and assessed values, so this
command rolls up to one row per property by keeping the entity row that covers
the whole of it (``whole_property_rank``, shared with the certified CAD import).
All three values come from that one row, so the sanity check compares values
from a single record.

A year whose file has any row for another tax year (a blank or all-zero year
included) is recorded as unavailable coverage (``entity_info_year_mismatch``),
as is one with any line too short for the layout (``entity_info_truncated``);
the year mismatch is the one recorded when a year has both. Nothing else about
the file is held to the CAD stage's whole-file strictness: historical years use
older layouts, and each year passes or fails on its own (ADR-0004, ADR-0012).
A year that fails this way, or any other way once its source was read, loses
its history rows, so a year that loaded earlier is not left showing old values
(#227). A failure to obtain the source at all (``ACQUISITION_FAILURE_CATEGORIES``)
leaves a year that is already available, and its rows, as they were. That
includes ``--skip-extract`` for a year with no extracted files (#254), or whose
extracted entity file did not come from the archive on disk (#283).

One more real-world wrinkle, confirmed while loading 2021-2025: BCAD's 2023
certified export is DEFLATE64-compressed, which Python's zipfile has never
supported (``NotImplementedError``, a long-standing stdlib gap -- not
specific to this archive or this project's handling of it). ``_extract``
falls back to the system ``7z`` binary (``p7zip-full``, added to the
Dockerfile) for exactly the archives that trip this.

Usage:
    python manage.py import_brazos_assessment_history
    python manage.py import_brazos_assessment_history --start-year 2021 --end-year 2025
    python manage.py import_brazos_assessment_history --years 3 --all-accounts
"""

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.brazos.models import (
    BrazosHistoricalCoverage,
    HistoricalCoverageFailure,
    HistoricalCoverageStatus,
    PropertyAccount,
)
from counties.brazos.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    iter_pacs_lines,
    malformed_numeric_fields,
)
from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    USER_AGENT,
    YEAR_RE,
    ZIP_RE,
    certified_archive_name,
    download_archive,
    extract_zip,
    resolve_timestamped_file,
)
from counties.brazos.source_validation import came_from_archive
from counties.brazos.tax_units import whole_property_rank
from counties.common.import_audit import audited_operation, record_sources
from counties.common.import_writers import (
    fenced_write,
    read_only_source_root,
    scratch_root,
    working_source_root,
)
from counties.common.tax_models import AssessmentHistory

#: How many recent years to default to when --start-year/--end-year are
#: omitted, matching Harris's import_assessment_history default window.
DEFAULT_YEAR_SPAN = 5

#: Below this fraction of rolled-up properties satisfying
#: market_value >= appraised_value >= assessed_value, refuse to load a year.
#: Guards against an unverified year (this project has only checked 2022 and
#: 2025) turning out to have a different field layout -- see the module and
#: ENTITY_INFO_LAYOUT docstrings for how this was verified for those two.
MIN_SANE_ORDER_FRACTION = Decimal("0.90")

COUNTY = "brazos"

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

#: The numeric ENTITY_INFO fields this import reads. A malformed one parses to
#: None like a blank one would, so each is counted instead of trusted. Only the
#: row kept per property is counted (the values the import writes), so
#: ``malformed_values_by_year`` is malformed values written, not in the file.
HISTORY_NUMERIC_FIELDS = frozenset(
    {"tax_year", "assessed_value", "appraised_value", "market_value"}
)


@dataclass(frozen=True)
class YearRollup:
    """One property's history values for a year, all taken from the one entity
    row that covers the whole property."""

    account_number: str
    assessed_value: Decimal | None
    appraised_value: Decimal | None
    market_value: Decimal | None
    #: Non-blank source values that did not parse and were read as None.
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


@dataclass(frozen=True)
class EntityInfoRollup:
    """One year's rollup and the entity rows it had to reject."""

    rollups: list[YearRollup]
    #: Rows whose tax year is not the requested year, a blank or all-zero year included.
    year_mismatch: int
    #: Lines shorter than ``ENTITY_INFO_DESCRIPTION.minimum_length``.
    truncated: int

    @property
    def rejection_category(self) -> HistoricalCoverageFailure | None:
        """The unavailable-coverage category a rejected row earns its year, if any."""
        if self.year_mismatch:
            return HistoricalCoverageFailure.ENTITY_INFO_YEAR_MISMATCH
        if self.truncated:
            return HistoricalCoverageFailure.ENTITY_INFO_TRUNCATED
        return None


class SourceRoots(NamedTuple):
    """Where one import reads its archives, reads files already extracted, and extracts.

    The last two are one working copy in a real import. A dry run must not change the
    folder it reads, so it extracts elsewhere.
    """

    downloads: Path
    already_extracted: Path
    extract_into: Path


class Command(BaseCommand):
    help = "Import multi-year Brazos assessed/appraised/market value history from BCAD."

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument("--start-year", type=int, help="First tax year to load (inclusive).")
        parser.add_argument(
            "--end-year",
            type=int,
            help="Last tax year to load (inclusive). Default: the newest year BCAD's "
            "portal offers.",
        )
        parser.add_argument(
            "--years",
            type=int,
            default=DEFAULT_YEAR_SPAN,
            help=f"When --start-year is omitted, how many years back from --end-year "
            f"to load (default {DEFAULT_YEAR_SPAN}).",
        )
        parser.add_argument(
            "--force", action="store_true", help="Re-download even if already on disk."
        )
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Use archives already on disk; do not scrape or download.",
        )
        parser.add_argument(
            "--skip-extract",
            action="store_true",
            help="Use files already extracted; do not re-extract archives. A year is not "
            "loaded, and an earlier load of it is kept, when it has no extracted files or "
            "its entity file did not come from the archive on disk. Extracted files are left "
            "by this command with --keep-extracted and by the certified property imports "
            "(refresh_brazos_annual, load_brazos_cad), or placed by hand.",
        )
        parser.add_argument(
            "--all-accounts",
            action="store_true",
            help="Load every account in each year's export, not just accounts already "
            "ingested as PropertyAccount rows (the export covers ~1.6M accounts "
            "including commercial and personal property).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Extract, parse and sanity-check every year whose archive is already on "
            "disk, reporting failures as warnings. Downloads nothing, writes no coverage "
            "or history, and keeps no copy or extracted files.",
        )
        parser.add_argument(
            "--keep-extracted",
            action="store_true",
            help="Keep uncompressed extracted data files on disk after loading (default: false, "
            "cleans up). Cannot be combined with --dry-run.",
        )

    # ------------------------------------------------------------------ portal

    def _list_archives(self, portal_url: str) -> dict[int, str]:
        """Every (year -> absolute .zip url) pair BCAD's portal currently offers.

        Unlike load_brazos_cad's _scrape_archive (which keeps only the
        highest year), every link on this page is a certified-year archive --
        no monthly/map-book noise to filter, unlike the GIS portal.
        """
        self.stdout.write(f"Scraping BCAD portal: {portal_url}")
        try:
            response = requests.get(portal_url, headers={"User-Agent": USER_AGENT}, timeout=30)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise CommandError(f"Failed to fetch BCAD portal: {exc}") from exc

        soup = BeautifulSoup(response.text, "lxml")
        archives: dict[int, str] = {}
        for anchor in soup.find_all("a", href=True):
            # str(): bs4 types an attribute value as possibly a list (the
            # multi-valued-attribute case, e.g. `class`), which href never is.
            href = str(anchor["href"])
            text = anchor.get_text(" ", strip=True)
            if not ZIP_RE.search(href):
                continue
            match = YEAR_RE.search(text) or YEAR_RE.search(href)
            if not match:
                continue
            year = int(match.group(0))
            archives[year] = requests.compat.urljoin(portal_url, href)

        if not archives:
            raise CommandError(
                f"No dated .zip archive links found at {portal_url}. "
                "The portal layout may have changed."
            )
        self.stdout.write(
            f"  found {len(archives)} certified years: {sorted(archives)[0]}-{sorted(archives)[-1]}"
        )
        return archives

    # ------------------------------------------------------------------ download/extract

    def _download(self, url: str, destination: Path, *, force: bool, dry_run: bool) -> Path:
        return download_archive(
            url,
            destination,
            force=force,
            dry_run=dry_run,
            log=lambda msg: self.stdout.write(f"  {msg}"),
        )

    def _extract(self, archive: Path, extract_dir: Path, *, dry_run: bool) -> None:
        try:
            extract_zip(
                archive,
                extract_dir,
                dry_run=dry_run,
                log=lambda msg: self.stdout.write(f"  {msg}"),
            )
        except NotImplementedError:
            # Confirmed real: BCAD's 2023 certified export uses DEFLATE64
            # compression, which Python's zipfile has never supported (a
            # long-standing stdlib gap, not a bug in this archive). `7z`
            # (p7zip-full, see Dockerfile) does support it.
            self.stdout.write(
                "  zipfile can't decompress this archive (likely DEFLATE64) -- "
                "falling back to 7z"
            )
            self._extract_with_7z(archive, extract_dir)

    @staticmethod
    def _extract_with_7z(archive: Path, extract_dir: Path) -> None:
        import shutil
        import subprocess

        if shutil.which("7z") is None:
            raise CommandError(
                f"{archive} needs `7z` to extract (zipfile doesn't support its "
                "compression method) but `7z` isn't installed. Install p7zip-full."
            )
        try:
            result = subprocess.run(
                ["7z", "x", f"-o{extract_dir}", "-y", str(archive)],
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            raise CommandError(f"7z timed out extracting {archive}") from exc
        if result.returncode != 0:
            raise CommandError(
                f"7z failed to extract {archive} (exit {result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )

    @staticmethod
    def _resolve_entity_info_file(extract_dir: Path) -> Path | None:
        """Locate APPRAISAL_ENTITY_INFO.TXT under ``extract_dir`` (see
        ``resolve_timestamped_file`` for the timestamp-prefix/newest-match
        rationale). ``warn_on_missing=False`` because ``handle()`` already
        raises a ``CommandError`` when this returns ``None``."""
        return resolve_timestamped_file(
            extract_dir, ENTITY_INFO_DESCRIPTION.filename, warn_on_missing=False
        )

    # ------------------------------------------------------------------ parse

    @staticmethod
    def _iter_lines(path: Path) -> Iterator[str]:
        return iter_pacs_lines(path)

    def _roll_up_year(
        self, entity_info_path: Path, tax_year: int, accounts: set[str] | None
    ) -> EntityInfoRollup:
        kept: dict[str, YearRollup] = {}
        kept_ranks: dict[str, tuple[bool, int, Decimal]] = {}
        mismatched = 0
        truncated = 0
        skipped_unscoped = 0

        for line in self._iter_lines(entity_info_path):
            if len(line) < ENTITY_INFO_DESCRIPTION.minimum_length:
                truncated += 1
                continue
            fields = ENTITY_INFO_DESCRIPTION.parse_fn(line)
            # A blank or all-zero year parses to None, which is not the requested year either.
            if fields.get("tax_year") != tax_year:
                mismatched += 1
                continue

            prop_id = fields["prop_id"]
            if not prop_id:
                continue
            if accounts is not None and prop_id not in accounts:
                skipped_unscoped += 1
                continue
            assessed_value = fields.get("assessed_value")
            rank = whole_property_rank(fields["tax_unit_code"], assessed_value)
            if prop_id in kept_ranks and rank <= kept_ranks[prop_id]:
                continue

            kept_ranks[prop_id] = rank
            kept[prop_id] = YearRollup(
                account_number=prop_id,
                assessed_value=assessed_value,
                appraised_value=fields.get("appraised_value"),
                market_value=fields.get("market_value"),
                malformed_values=sum(
                    1
                    for name in malformed_numeric_fields(line, ENTITY_INFO_DESCRIPTION.layout)
                    if name in HISTORY_NUMERIC_FIELDS
                ),
            )

        if accounts is not None:
            self.stdout.write(
                f"  scoped to already-ingested accounts: kept {len(kept):,}, "
                f"skipped {skipped_unscoped:,} not in PropertyAccount"
            )
        return EntityInfoRollup(list(kept.values()), year_mismatch=mismatched, truncated=truncated)

    def _verify_sane_order(self, tax_year: int, rollups: list[YearRollup]) -> None:
        # A row with a malformed value is checkable and fails: otherwise a year
        # that parses mostly to None would pass on its few readable rows.
        checkable = [r for r in rollups if r.market_value is not None or r.malformed_values]
        if not checkable:
            raise CommandError(
                f"No rows for tax_year {tax_year} had a market_value -- refusing to "
                "trust this year's field layout. Confirm APPRAISAL_ENTITY_INFO.TXT "
                "for this year matches the offsets documented in parsers/pacs.py's "
                "ENTITY_INFO_LAYOUT before retrying."
            )
        sane = sum(1 for r in checkable if r.is_sanely_ordered and not r.malformed_values)
        fraction = Decimal(sane) / Decimal(len(checkable))
        self.stdout.write(
            f"  sanity check: {sane:,}/{len(checkable):,} properties satisfy "
            f"market >= appraised >= assessed ({fraction:.1%})"
        )
        if fraction < MIN_SANE_ORDER_FRACTION:
            raise CommandError(
                f"Only {fraction:.1%} of tax_year {tax_year} rows satisfy "
                f"market >= appraised >= assessed (need >= {MIN_SANE_ORDER_FRACTION:.0%}). "
                "This year's export likely uses a different record layout than the "
                "ones verified in ENTITY_INFO_LAYOUT's docstring -- refusing to load "
                "it rather than write unreliable values. Re-verify the byte offsets "
                "against this year's real export before retrying."
            )

    def _record_year_failure(
        self, tax_year: int, failure: HistoricalCoverageFailure, *, dry_run: bool
    ) -> None:
        # The stored category, exactly as earlier imports wrote it (ADR-0024).
        failure_category = failure.value
        if dry_run:
            # Reported only: a dry run writes no coverage and no evidence beyond its own.
            self._operation.warnings.append(f"History {tax_year}: {failure_category} (dry run)")
            return
        with fenced_write():
            if failure in ACQUISITION_FAILURE_CATEGORIES:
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
        if kept:
            # No newer source was read, so the year's earlier qualified load stands.
            self._operation.warnings.append(
                f"History {tax_year}: {failure_category} (kept the earlier load)"
            )
            return
        self._operation.warnings.append(f"History {tax_year}: {failure_category}")
        self._operation.evidence.setdefault("unavailable_years", {})[
            str(tax_year)
        ] = failure_category

    # ------------------------------------------------------------------ main

    def handle(self, *args, **options):
        if options["dry_run"] and options["keep_extracted"]:
            raise CommandError(
                "--keep-extracted cannot be combined with --dry-run: a dry run keeps no "
                "extracted files."
            )
        with audited_operation(
            "brazos",
            "assessment_history",
            actor=options["actor"],
            requested_year=options.get("end_year"),
        ) as operation:
            self._operation = operation
            with self._source_roots(dry_run=options["dry_run"]) as roots:
                self._handle(roots, **options)

    @contextmanager
    def _source_roots(self, *, dry_run: bool) -> Iterator[SourceRoots]:
        download_root = Path(settings.BCAD_DOWNLOAD_DIR)
        extract_root = Path(settings.BCAD_EXTRACT_DIR)
        if not dry_run:
            with fenced_write():
                downloads = working_source_root(download_root)
                extracted = working_source_root(extract_root)
            yield SourceRoots(downloads, extracted, extracted)
            return
        with fenced_write():
            downloads = read_only_source_root(download_root)
            extracted = read_only_source_root(extract_root)
        scratch = scratch_root(extract_root)
        try:
            yield SourceRoots(downloads, extracted, scratch)
        finally:
            self._remove_scratch(scratch)

    def _remove_scratch(self, scratch: Path) -> None:
        # Not fenced: only this operation uses its scratch folder, and it must go even
        # when the import is ending because it lost the county writer.
        if not scratch.exists():
            return
        try:
            shutil.rmtree(scratch)
        except OSError as exc:
            self._warn(f"Dry-run extraction cleanup failed for {scratch}: {exc}")

    def _warn(self, warning: str) -> None:
        self._operation.warnings.append(warning)
        self.stdout.write(self.style.WARNING(warning))

    def _handle(self, roots: SourceRoots, **options):
        force: bool = options["force"]
        skip_download: bool = options["skip_download"]
        skip_extract: bool = options["skip_extract"]
        dry_run: bool = options["dry_run"]
        all_accounts: bool = options["all_accounts"]

        download_dir = roots.downloads
        extract_root = roots.already_extracted if skip_extract else roots.extract_into

        archives: dict[int, str] = {}
        if not skip_download:
            try:
                archives = self._list_archives(BCAD_PORTAL_URL)
            except (CommandError, OSError, requests.RequestException) as exc:
                requested_end_year = options.get("end_year")
                if requested_end_year is None:
                    raise CommandError(
                        "Could not list BCAD history sources to determine the latest year. "
                        "Retry later or pass --end-year to record the affected years."
                    ) from exc
                requested_start_year = options.get("start_year")
                if requested_start_year is None:
                    requested_start_year = requested_end_year - options["years"] + 1
                if requested_start_year > requested_end_year:
                    raise CommandError(
                        "--start-year must be less than or equal to --end-year"
                    ) from exc
                for year in range(requested_start_year, requested_end_year + 1):
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.SOURCE_LISTING_FAILED, dry_run=dry_run
                    )
                outcome = "could not verify" if dry_run else "recorded the failure for"
                self.stdout.write(
                    self.style.WARNING(
                        f"BCAD source listing failed; {outcome} "
                        f"{requested_start_year}-{requested_end_year}: {exc}"
                    )
                )
                return

        end_year = options.get("end_year")
        if end_year is None:
            if archives:
                end_year = max(archives)
            else:
                raise CommandError(
                    "--end-year is required when --skip-download is set (no portal "
                    "scrape to infer it from)."
                )
        if options["years"] < 1:
            raise CommandError("--years must be at least 1")
        start_year = options.get("start_year")
        if start_year is None:
            start_year = end_year - options["years"] + 1
        if start_year > end_year:
            raise CommandError("--start-year must be less than or equal to --end-year")

        years = list(range(start_year, end_year + 1))
        self._operation.evidence.update(target_years=years, dry_run=dry_run)
        self.stdout.write(f"Loading Brazos assessment history for {years}")

        accounts: set[str] | None = None
        if not all_accounts:
            accounts = set(PropertyAccount.objects.values_list("prop_id", flat=True))
            if not accounts:
                raise CommandError(
                    "No PropertyAccount rows exist to scope the import to. Run "
                    "load_brazos_cad first, or pass --all-accounts."
                )

        per_year_rollups: dict[int, list[YearRollup]] = {}

        for year in years:
            self.stdout.write(f"\n== {year} ==")
            archive = download_dir / certified_archive_name(year)
            extract_dir = extract_root / str(year)

            if not skip_download:
                url = archives.get(year)
                if url is None:
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.SOURCE_UNAVAILABLE, dry_run=dry_run
                    )
                    self.stdout.write(
                        self.style.WARNING(f"  source unavailable for {year}; continuing")
                    )
                    continue
                try:
                    with fenced_write():
                        self._download(url, archive, force=force, dry_run=dry_run)
                except (CommandError, OSError, requests.RequestException) as exc:
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.SOURCE_DOWNLOAD_FAILED, dry_run=dry_run
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"  source download failed for {year}: {exc}; continuing"
                        )
                    )
                    continue
            elif not archive.exists() and not dry_run:
                self._record_year_failure(
                    year, HistoricalCoverageFailure.SOURCE_UNAVAILABLE, dry_run=dry_run
                )
                self.stdout.write(
                    self.style.WARNING(f"  source unavailable for {year}; continuing")
                )
                continue
            if dry_run and not archive.exists():
                # A dry run downloads nothing, so it cannot check a year it lacks.
                message = f"cannot verify {year}: archive not downloaded"
                self._operation.warnings.append(message)
                self.stdout.write(self.style.WARNING(f"  {message}"))
                continue

            if skip_extract and not extract_dir.is_dir():
                # Never extracted, so no source was read and none was refused (#254).
                self._record_year_failure(
                    year, HistoricalCoverageFailure.SOURCE_UNAVAILABLE, dry_run=dry_run
                )
                self.stdout.write(
                    self.style.WARNING(f"  no extracted files found for {year}; continuing")
                )
                continue

            if not skip_extract:
                try:
                    with fenced_write():
                        # Real even in a dry run: extract_dir is then in its scratch
                        # folder, never in the base root or a retained copy.
                        self._extract(archive, extract_dir, dry_run=False)
                except (CommandError, OSError) as exc:
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.SOURCE_EXTRACT_FAILED, dry_run=dry_run
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"  source extraction failed for {year}: {exc}; continuing"
                        )
                    )
                    if options["keep_extracted"]:
                        # Kept, it would tell a later --skip-extract import that this year
                        # was extracted without an entity file, which rejects a loaded year
                        # (#254). Otherwise the final cleanup removes it.
                        self._remove_extraction(extract_dir, "Failed-extraction cleanup failed")
                    continue

            try:
                entity_info_path = self._resolve_entity_info_file(extract_dir)
                if entity_info_path is None:
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.ENTITY_INFO_MISSING, dry_run=dry_run
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"  entity information unavailable for {year}; continuing"
                        )
                    )
                    continue
                if skip_extract and not came_from_archive(entity_info_path, archive):
                    # The archive on disk was not extracted, so its rows are as unread as
                    # those of one never extracted (#254), and it is no source of this file.
                    self._record_year_failure(
                        year, HistoricalCoverageFailure.SOURCE_UNAVAILABLE, dry_run=dry_run
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"  the files extracted for {year} did not come from "
                            f"{archive.name}; run again without --skip-extract to load that "
                            "archive; continuing"
                        )
                    )
                    continue
                if not dry_run:
                    # Retention protects recorded sources, so a dry run records none.
                    record_sources(
                        self._operation,
                        [archive, entity_info_path],
                        source_year=year,
                        target_year=year,
                        source_url=archives.get(year),
                    )
                rollup = self._roll_up_year(entity_info_path, year, accounts)
                rollups = rollup.rollups
                if not dry_run:
                    self._operation.evidence.setdefault("entity_info_rejections_by_year", {})[
                        str(year)
                    ] = {"year_mismatch": rollup.year_mismatch, "truncated": rollup.truncated}
                malformed = sum(r.malformed_values for r in rollups)
                if not dry_run:
                    self._operation.evidence.setdefault("malformed_values_by_year", {})[
                        str(year)
                    ] = malformed
                if malformed:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  {malformed:,} malformed numeric values read as empty"
                        )
                    )
                if rollup.rejection_category is not None:
                    self._record_year_failure(year, rollup.rejection_category, dry_run=dry_run)
                    self.stdout.write(
                        self.style.WARNING(
                            f"  entity information for {year} has "
                            f"{rollup.year_mismatch:,} wrong-year row(s) and "
                            f"{rollup.truncated:,} truncated line(s); continuing"
                        )
                    )
                    continue
                self._verify_sane_order(year, rollups)
            except (OSError, UnicodeError) as exc:
                self._record_year_failure(
                    year, HistoricalCoverageFailure.ENTITY_INFO_READ_FAILED, dry_run=dry_run
                )
                self.stdout.write(
                    self.style.WARNING(
                        f"  entity information could not be read for {year}: {exc}; continuing"
                    )
                )
                continue
            except CommandError:
                self._record_year_failure(
                    year, HistoricalCoverageFailure.ENTITY_INFO_PREFLIGHT_FAILED, dry_run=dry_run
                )
                self.stdout.write(
                    self.style.WARNING(f"  entity preflight failed for {year}; continuing")
                )
                continue
            self.stdout.write(f"  rolled up {len(rollups):,} properties for {year}")
            per_year_rollups[year] = rollups

        if dry_run:
            self.stdout.write(self.style.WARNING("\n[dry-run] nothing written"))
            return

        total_written = 0
        for year, rollups in per_year_rollups.items():
            with fenced_write():
                # The shared table remains county scoped; each qualified year
                # commits independently so an old layout cannot block newer data.
                AssessmentHistory.objects.filter(tax_year=year, county=COUNTY).delete()
                instances = [
                    AssessmentHistory(
                        account_number=r.account_number,
                        tax_year=year,
                        county=COUNTY,
                        assessed_value=r.assessed_value,
                        appraised_value=r.appraised_value,
                        market_value=r.market_value,
                        cap_account=r.cap_account,
                    )
                    for r in rollups
                ]
                AssessmentHistory.objects.bulk_create(instances, batch_size=5000)
                BrazosHistoricalCoverage.objects.update_or_create(
                    tax_year=year,
                    defaults={
                        "status": HistoricalCoverageStatus.AVAILABLE,
                        "failure_category": "",
                    },
                )
                total_written += len(instances)
            self._operation.evidence.update(committed=True)
            self._operation.evidence.setdefault("rows_by_year", {})[str(year)] = len(instances)

        self._operation.evidence.update(
            records_loaded=total_written, years_processed=len(per_year_rollups)
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"\nLoaded {total_written:,} AssessmentHistory rows for "
                f"{len(per_year_rollups)} year(s) ({start_year}-{end_year})."
            )
        )

        if not skip_extract and not options["keep_extracted"]:
            self._clean_up_extractions(years, extract_root)

    def _clean_up_extractions(self, years: list[int], extract_root: Path) -> None:
        results = [
            self._remove_extraction(extract_root / str(year), "Post-commit cleanup failed")
            for year in years
        ]
        if all(results):
            self.stdout.write(self.style.SUCCESS("Cleaned up uncompressed extracted files."))

    def _remove_extraction(self, year_extract_dir: Path, warning_prefix: str) -> bool:
        """Remove one year's extracted files, warning instead of failing if they stay."""
        if not year_extract_dir.exists():
            return True
        try:
            with fenced_write():
                shutil.rmtree(year_extract_dir)
        except OSError as exc:
            self._warn(f"{warning_prefix} for {year_extract_dir}: {exc}")
            return False
        return True
