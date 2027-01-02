"""Load multi-year assessed-value history for Brazoria County from BCAD's
certified-data-downloads archive.

BCAD keeps past certified rolls available in its public pCloud folders, located
through ``portal.DOWNLOAD_PAGE_URL``. Each year is a standalone archive
(``portal.certified_archive_name``) in the same PACS format
``load_brazoria_cad`` already parses for the current year.
Unlike HCAD's ``real_acct.txt``, no file in this export carries a prior-year
value column -- there is no "diff two years" step here. Each year's own
``APPRAISAL_ENTITY_INFO.TXT`` already has that year's assessed/appraised/
market value, so this command is a per-year download-extract-parse loop, one
``AssessmentHistory`` row written directly per (property, year). The
year-to-year comparison ``evaluate_cap_status`` needs comes for free once
multiple years' rows exist in the table: it walks consecutive tax_year rows
itself (see ``counties.common.analysis.assessment_history_rows``), the same
way it already does for Harris.

Each year is settled at the end of its turn, before the next one is read. An error that ends the
import therefore leaves the years before it settled, and the site can show new and old years side
by side until the import is run again. The files unpacked for a year go before the next year is
unpacked. Every account in a year's file is loaded, whether or not its home is published.

What is read from a year's file, and what happens to a year whose source is refused or could not
be obtained, is in ``counties/brazoria/history_year.py``.

Usage:
    python manage.py import_brazoria_assessment_history
    python manage.py import_brazoria_assessment_history --start-year 2021 --end-year 2025
    python manage.py import_brazoria_assessment_history --years 3
"""

import shutil
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.brazoria.history_year import RefusedYear, YearOutcome, examine, expect_years, settle
from counties.brazoria.models import (
    BrazoriaPropertySnapshot,
    HistoricalCoverageFailure,
)
from counties.brazoria.portal import (
    DOWNLOAD_PAGE_URL,
    certified_archive_name,
    extract_zip,
    fetch_page,
    fetch_pcloud_file,
    offered_certified_rolls,
    preferred_certified_rolls,
)
from counties.common.import_audit import audited_operation
from counties.common.import_source_selection import (
    read_only_source_root,
    scratch_root,
    warn_of_newer_version,
    working_source_root,
)
from counties.common.import_writers import fenced_write

#: How many recent years to default to when --start-year/--end-year are
#: omitted, matching Harris's import_assessment_history default window.
DEFAULT_YEAR_SPAN = 5


class _PrintFailed(Exception):
    """A print failed while a source was being obtained.

    It is no ``OSError``, so the ``except`` for a source that could not be obtained lets it
    through, and a closed terminal is not recorded as a failure of the source.
    """

    def __init__(self, error: OSError) -> None:
        super().__init__(str(error))
        self.error = error


class SourceRoots(NamedTuple):
    """Where one import reads its archives, reads files already extracted, and extracts.

    The last two are one working copy in a real import. A dry run must not change the
    folder it reads, so it extracts elsewhere.
    """

    downloads: Path
    already_extracted: Path
    extract_into: Path


class Command(BaseCommand):
    help = "Import multi-year Brazoria assessed/appraised/market value history from BCAD."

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
            "(refresh_brazoria_annual, load_brazoria_cad), or placed by hand.",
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

    # ------------------------------------------------------------------ printing

    def _log(self, message: str) -> None:
        """Print a line of a step whose ``OSError`` counts as a failure of the source."""
        try:
            self.stdout.write(message)
        except OSError as exc:
            raise _PrintFailed(exc) from exc

    def _refuse(self, refused: RefusedYear, *, dry_run: bool) -> None:
        """Settle a refused year, then say why it was refused."""
        settle(self._operation, refused, dry_run=dry_run)
        self.stdout.write(self.style.WARNING(refused.message))

    # ------------------------------------------------------------------ portal

    def _list_archives(self, portal_url: str) -> dict[int, object]:
        """The full certified roll BCAD offers for each year."""
        page = fetch_page(portal_url)
        offered = offered_certified_rolls(page, portal_url)
        dated = {year: files for year, files in offered.items() if year is not None}
        if not dated:
            raise CommandError(
                f"No dated full certified roll .zip links found at {portal_url}. "
                "The portal layout may have changed."
            )
        self._log(f"  found {len(dated)} certified years: {min(dated)}-{max(dated)}")
        preferred = {year: preferred_certified_rolls(files) for year, files in dated.items()}
        self._clashing_exports = {
            year: files for year, files in preferred.items() if len(files) > 1
        }
        return {
            year: files[0]
            for year, files in preferred.items()
            if year not in self._clashing_exports
        }

    # ------------------------------------------------------------------ download/extract

    def _download(self, source_file, destination: Path, *, force: bool, dry_run: bool) -> str:
        chosen = fetch_pcloud_file(
            source_file,
            destination,
            force=force,
            dry_run=dry_run,
            log=lambda msg: self._log(f"  {msg}"),
        )
        return chosen.url

    def _extract(self, archive: Path, extract_dir: Path, *, dry_run: bool) -> None:
        extract_zip(
            archive,
            extract_dir,
            dry_run=dry_run,
            log=lambda msg: self._log(f"  {msg}"),
        )

    # ------------------------------------------------------------------ main

    def handle(self, *args, **options):
        if options["dry_run"] and options["keep_extracted"]:
            raise CommandError(
                "--keep-extracted cannot be combined with --dry-run: a dry run keeps no "
                "extracted files."
            )
        with audited_operation(
            "brazoria",
            "assessment_history",
            actor=options["actor"],
            requested_year=options.get("end_year"),
        ) as operation:
            self._operation = operation
            # Filled by ``_list_archives``: each year with several exports, and their addresses.
            self._clashing_exports: dict[int, list[str]] = {}
            with self._source_roots(dry_run=options["dry_run"]) as roots:
                try:
                    self._handle(roots, **options)
                except _PrintFailed as failed:
                    raise failed.error from None

    @contextmanager
    def _source_roots(self, *, dry_run: bool) -> Iterator[SourceRoots]:
        download_root = Path(settings.BRAZORIA_DOWNLOAD_DIR)
        extract_root = Path(settings.BRAZORIA_EXTRACT_DIR)
        if not dry_run:
            with fenced_write():
                downloads = working_source_root(download_root)
                extracted = working_source_root(extract_root, extracted=True)
            yield SourceRoots(downloads, extracted, extracted)
            return
        with fenced_write():
            reading_downloads = read_only_source_root(download_root)
            reading_extracted = read_only_source_root(extract_root, extracted=True)
        scratch = scratch_root(extract_root)
        try:
            with reading_downloads as downloads, reading_extracted as extracted:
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
        # With --skip-extract the files are another import's, or were placed by hand.
        keep_extracted: bool = options["keep_extracted"] or skip_extract

        download_dir = roots.downloads
        extract_root = roots.already_extracted if skip_extract else roots.extract_into

        archives: dict[int, object] = {}
        if not skip_download:
            try:
                archives = self._list_archives(DOWNLOAD_PAGE_URL)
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
                outcome = "could not verify" if dry_run else "recorded the failure for"
                message = (
                    f"BCAD source listing failed; {outcome} "
                    f"{requested_start_year}-{requested_end_year}: {exc}"
                )
                for year in range(requested_start_year, requested_end_year + 1):
                    refused = RefusedYear(
                        year, HistoricalCoverageFailure.SOURCE_LISTING_FAILED, message
                    )
                    settle(self._operation, refused, dry_run=dry_run)
                self.stdout.write(self.style.WARNING(message))
                return

        end_year = options.get("end_year")
        if end_year is None:
            active = BrazoriaPropertySnapshot.objects.filter(is_active=True).first()
            offered = {*archives, *self._clashing_exports}
            if active is not None:
                end_year = active.tax_year
            elif offered:
                end_year = max(offered)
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
        if not dry_run:
            expect_years(self._operation, years)
        self.stdout.write(f"Loading Brazoria assessment history for {years}")

        total_written = 0
        years_written = 0

        for year in years:
            self.stdout.write(f"\n== {year} ==")
            archive = download_dir / certified_archive_name(year)
            extract_dir = extract_root / str(year)
            with self._unpacked(extract_dir, keep=keep_extracted, dry_run=dry_run):
                source_url: str | None = None

                if not skip_download:
                    source_file = archives.get(year)
                    if source_file is None:
                        refused = RefusedYear(
                            year,
                            HistoricalCoverageFailure.SOURCE_UNAVAILABLE,
                            f"  source unavailable for {year}; continuing",
                            outcome=(
                                YearOutcome.OFFERED_SEVERAL_TIMES
                                if year in self._clashing_exports
                                else YearOutcome.NOT_OFFERED
                            ),
                        )
                        settle(self._operation, refused, dry_run=dry_run)
                        if year in self._clashing_exports:
                            names = ", ".join(
                                file.identity for file in self._clashing_exports[year]
                            )
                            message = (
                                f"BCAD lists more than one full certified roll for {year}: {names}"
                            )
                            self.stdout.write(self.style.WARNING(f"  {message}"))
                        self.stdout.write(self.style.WARNING(refused.message))
                        continue
                    try:
                        with fenced_write():
                            source_url = (
                                self._download(source_file, archive, force=force, dry_run=dry_run)
                                or None
                            )
                    except (CommandError, OSError, requests.RequestException) as exc:
                        refused = RefusedYear(
                            year,
                            HistoricalCoverageFailure.SOURCE_DOWNLOAD_FAILED,
                            f"  source download failed for {year}: {exc}; continuing",
                        )
                        self._refuse(refused, dry_run=dry_run)
                        continue
                elif not archive.exists() and not dry_run:
                    refused = RefusedYear(
                        year,
                        HistoricalCoverageFailure.SOURCE_UNAVAILABLE,
                        f"  source unavailable for {year}; continuing",
                    )
                    self._refuse(refused, dry_run=dry_run)
                    continue
                if dry_run and not archive.exists():
                    # A dry run downloads nothing, so it cannot check a year it lacks.
                    message = f"cannot verify {year}: archive not downloaded"
                    self._operation.warnings.append(message)
                    self.stdout.write(self.style.WARNING(f"  {message}"))
                    continue

                if skip_extract and not extract_dir.is_dir():
                    # Never extracted, so no source was read and none was refused (#254).
                    refused = RefusedYear(
                        year,
                        HistoricalCoverageFailure.SOURCE_UNAVAILABLE,
                        f"  no extracted files found for {year}; continuing",
                    )
                    self._refuse(refused, dry_run=dry_run)
                    continue

                newer_version = warn_of_newer_version(archive)
                if newer_version is not None:
                    self.stdout.write(self.style.WARNING(f"  {newer_version}"))

                if not skip_extract:
                    try:
                        with fenced_write():
                            # Real even in a dry run: extract_dir is then in its scratch
                            # folder, never in the base root or a retained copy.
                            self._extract(archive, extract_dir, dry_run=False)
                    except (CommandError, OSError) as exc:
                        refused = RefusedYear(
                            year,
                            HistoricalCoverageFailure.SOURCE_EXTRACT_FAILED,
                            f"  source extraction failed for {year}: {exc}; continuing",
                        )
                        self._refuse(refused, dry_run=dry_run)
                        if options["keep_extracted"]:
                            # Kept, it would tell a later --skip-extract import that this year
                            # was extracted without an entity file, which rejects a loaded year
                            # (#254). Otherwise ``_unpacked`` removes it.
                            self._remove_extraction(extract_dir, "Failed-extraction cleanup failed")
                        continue

                answer = examine(
                    self._operation,
                    year,
                    archive,
                    extract_dir,
                    extracted_earlier=skip_extract,
                    source_url=source_url,
                    dry_run=dry_run,
                )
                for line in answer.lines:
                    self.stdout.write(
                        self.style.WARNING(line.text) if line.is_warning else line.text
                    )
                if isinstance(answer, RefusedYear):
                    self._refuse(answer, dry_run=dry_run)
                    continue
                settle(self._operation, answer, dry_run=dry_run)
                total_written += len(answer.rollups)
                years_written += 1
                # Let its rows go before the next year's are read.
                del answer

        if dry_run:
            self.stdout.write(self.style.WARNING("\n[dry-run] nothing written"))
            return

        self._operation.evidence.update(records_loaded=total_written, years_processed=years_written)

        self.stdout.write(
            self.style.SUCCESS(
                f"\nLoaded {total_written:,} AssessmentHistory rows for "
                f"{years_written} year(s) ({start_year}-{end_year})."
            )
        )

    @contextmanager
    def _unpacked(self, extract_dir: Path, *, keep: bool, dry_run: bool) -> Iterator[None]:
        """Remove the year's unpacked files as its turn ends, also when it ends with an error.

        Five years at once can fill a disk, so they go before the next year is unpacked.
        """
        try:
            yield
        except BaseException:
            # After an error in a dry run, ``_remove_scratch`` removes the whole scratch folder.
            if not keep and not dry_run and extract_dir.exists():
                # Not fenced, because the error can be that the county writer was lost. Only this
                # operation uses the folder: no later import starts from the files of a failed one.
                try:
                    shutil.rmtree(extract_dir)
                except OSError as exc:
                    self._operation.warnings.append(
                        f"Failed-import cleanup failed for {extract_dir}: {exc}"
                    )
            raise
        if keep:
            return
        if dry_run:
            # ``_remove_scratch`` tries again at the end, and warns.
            with suppress(OSError):
                shutil.rmtree(extract_dir)
            return
        self._remove_extraction(extract_dir, "Post-commit cleanup failed")

    def _remove_extraction(self, year_extract_dir: Path, warning_prefix: str) -> None:
        """Remove one year's extracted files, warning instead of failing if they stay."""
        if not year_extract_dir.exists():
            return
        try:
            with fenced_write():
                shutil.rmtree(year_extract_dir)
        except OSError as exc:
            self._warn(f"{warning_prefix} for {year_extract_dir}: {exc}")
            return
        self.stdout.write("  Cleaned up uncompressed extracted files.")
