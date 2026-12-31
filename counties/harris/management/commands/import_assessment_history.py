from __future__ import annotations

import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.common.import_audit import audited_operation, record_history_check, record_sources
from counties.common.import_source_digests import file_digest
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.import_writers import fenced_write
from counties.common.tax_models import AssessmentHistory
from counties.harris.assessment_history import HEARING_MEMBER, AssessmentHistoryImporter
from counties.harris.etl_pipeline import DownloadManager, ETLConfig, ExtractManager
from counties.harris.etl_pipeline.config import DataSource
from counties.harris.etl_pipeline.download import DownloadResult
from counties.harris.etl_pipeline.extract import ZIP_READ_ERRORS
from counties.harris.etl_pipeline.logging import ETLLogger
from counties.harris.history_check import check_imported_history
from counties.harris.management.commands._force_download import (
    add_force_download_argument,
    refuse_force_without_download,
)
from counties.harris.source_catalog import (
    DEFAULT_HCAD_SOURCE_CATALOG,
    REAL_ACCT_MEMBER_PATH,
    HcadSourceId,
)


class HistorySource(NamedTuple):
    """A history source's name in stored messages, and the file the importer reads.

    The label is fixed here, not read from the catalog, so that renaming a source's display
    name does not reword stored evidence (ADR-0024).
    """

    label: str
    member_path: Path


#: The history sources, in download order; only the real-account archive is required.
HISTORY_SOURCES = {
    HcadSourceId.REAL_ACCOUNT_OWNER: HistorySource("Real Account Owner", REAL_ACCT_MEMBER_PATH),
    HcadSourceId.HEARING_FILES: HistorySource("Hearing Files", HEARING_MEMBER),
}
REQUIRED_SOURCE = HcadSourceId.REAL_ACCOUNT_OWNER


class Command(BaseCommand):
    help = "Import multi-year assessed value history from HCAD Real Account and Hearing files"

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        current_year = datetime.now().year
        parser.add_argument("--start-year", type=int, default=current_year - 4)
        parser.add_argument("--end-year", type=int, default=current_year)
        parser.add_argument("--skip-download", action="store_true")
        add_force_download_argument(parser)
        parser.add_argument(
            "--skip-years-not-offered",
            action="store_true",
            help=(
                "Load the other years when HCAD does not have the real-account file of one, and "
                "store that year as not offered. Without this option only the newest of several "
                "years can be missing. The import still fails when HCAD has none of the years, or "
                "when a download fails any other way."
            ),
        )
        parser.add_argument(
            "--skip-extract",
            action="store_true",
            help=(
                "Load the text files already extracted. A file that did not come from the zip "
                "beside it, or whose zip cannot be read, stops the import. Without this option "
                "only files extracted from the zips load: a year whose hearing zip cannot be "
                "read keeps its stored rows, or loads without hearing values if it has none, and "
                "of the text files placed by hand with no zip beside them, a real-account file "
                "stops the import and a hearing file is ignored. With or without this option, a "
                f"year whose hearing zip does not hold {HEARING_MEMBER.name} at its top level "
                "keeps its stored rows, or loads without hearing values if it has none."
            ),
        )
        parser.add_argument(
            "--keep-extracted",
            action="store_true",
            help=(
                "Keep uncompressed extracted data files on disk after loading (default: false, "
                "cleans up)"
            ),
        )
        parser.add_argument(
            "--download-root",
            type=str,
            default=str(Path(settings.HCAD_DOWNLOAD_DIR) / "assessment_history"),
        )
        parser.add_argument(
            "--extract-root",
            type=str,
            default=str(Path(settings.HCAD_EXTRACT_DIR) / "assessment_history"),
        )

    def handle(self, *args, **options):
        with audited_operation(
            "harris",
            "assessment_history",
            actor=options["actor"],
            requested_year=options["end_year"],
        ) as operation:
            self._operation = operation
            self._handle(operation, *args, **options)

    def _handle(self, operation, *args, **options):
        start_year = options["start_year"]
        end_year = options["end_year"]
        if start_year > end_year:
            raise CommandError("--start-year must be less than or equal to --end-year")

        refuse_force_without_download(options)
        skip_not_offered = options["skip_years_not_offered"]
        if skip_not_offered and options["skip_download"]:
            raise CommandError(
                "--skip-years-not-offered cannot be combined with --skip-download, which does not "
                "ask HCAD for any year."
            )

        with fenced_write():
            download_root = working_source_root(Path(options["download_root"]))
            extract_root = working_source_root(Path(options["extract_root"]), extracted=True)
        self._base_download_root = Path(options["download_root"])
        skip_download = options["skip_download"]
        skip_extract = options["skip_extract"]
        keep_extracted = options["keep_extracted"]

        years = list(range(start_year, end_year + 1))
        operation.evidence["target_years"] = years
        operation.evidence["years_without_hearing_file"] = []
        self._not_offered: list[int] = []
        if skip_not_offered:
            operation.evidence["years_not_offered"] = self._not_offered
        years_to_load = []
        for year in years:
            with fenced_write():
                prepared = self._prepare_year_data(
                    year=year,
                    download_root=download_root,
                    extract_root=extract_root,
                    skip_download=skip_download,
                    skip_extract=skip_extract,
                    force_download=options["force_download"],
                    skip_if_not_posted=skip_not_offered or start_year < year == end_year,
                    newest=year == end_year,
                )
            if not prepared:
                continue
            years_to_load.append(year)
            record_sources(
                operation,
                sorted((extract_root / str(year)).rglob("*.txt")),
                source_year=None,
                selected_year=year,
            )
            record_sources(
                operation,
                sorted((download_root / str(year)).glob("*.zip")),
                source_year=None,
                selected_year=year,
            )

        if skip_not_offered and self._not_offered == years:
            requested = str(end_year) if start_year == end_year else f"{start_year} to {end_year}"
            raise CommandError(f"HCAD has no Real Account Owner file for {requested}")

        importer = AssessmentHistoryImporter(warnings=operation.warnings)
        with fenced_write():
            counts = importer.import_years(years_to_load, extract_root)
        operation.evidence.update(
            records_loaded=counts.records_loaded,
            years_processed=counts.years_processed,
            committed=True,
            observed_source_years=sorted(counts.source_years),
            rows_by_tax_year=counts.tax_year_counts,
        )

        if not skip_extract and not keep_extracted and extract_root.exists():
            with fenced_write():
                shutil.rmtree(extract_root)
            self.stdout.write(self.style.SUCCESS("Cleaned up uncompressed extracted files."))

        # Last, because a database session lost during it takes the county writer along.
        mismatch = record_history_check(operation, lambda: check_imported_history(years_to_load))
        if mismatch:
            self.stdout.write(self.style.WARNING(mismatch))

        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {counts.records_loaded} assessment history rows for "
                f"{counts.years_processed} year(s)."
            )
        )

    def _prepare_year_data(
        self,
        *,
        year: int,
        download_root: Path,
        extract_root: Path,
        skip_download: bool,
        skip_extract: bool,
        force_download: bool,
        skip_if_not_posted: bool,
        newest: bool,
    ) -> bool:
        """Put the year's files where the importer reads them, or return False to skip the year.

        A year is skipped when ``skip_if_not_posted`` is set and HCAD answers 404 for its
        real-account file, or when its rows are already stored and its hearing file is missing
        only because the download failed, the archive cannot be extracted, or the archive does
        not hold the file at its top level: loading it could replace hearing values by certified
        ones.
        """
        config = ETLConfig.from_env()
        if force_download:
            config.download.skip_if_unchanged = False
        config.download_dir = download_root / str(year)
        config.extract_dir = extract_root / str(year)
        config.log_dir = Path(settings.HCAD_LOG_DIR) / "assessment_history" / str(year)
        config.download_dir.mkdir(parents=True, exist_ok=True)
        config.extract_dir.mkdir(parents=True, exist_ok=True)
        config.log_dir.mkdir(parents=True, exist_ok=True)

        logger = ETLLogger(name="etl_orchestrator", operation_id=str(self._operation.pk))
        download_manager = DownloadManager(config, logger, data_year=year, exact_year=True)
        extract_manager = ExtractManager(config, logger)
        sources = self._history_sources()
        failed: dict[HcadSourceId, DownloadResult] = {}

        if not skip_download:
            results = download_manager.download_batch(sources, max_parallel=1)
            failed = {result.source.source_id: result for result in results if not result.success}

        if REQUIRED_SOURCE in failed:
            not_posted = failed[REQUIRED_SOURCE].not_found
            if not_posted and skip_if_not_posted:
                self._not_offered.append(year)
                self._operation.warnings.append(
                    f"Real Account Owner for {year} is not posted{' yet' if newest else ''}; "
                    f"skipped {year} and left its stored rows as they were"
                )
                return False
            if not_posted:
                self._operation.warnings.append(f"Real Account Owner for {year} is not posted")
            raise CommandError(f"Failed to download Real Account Owner for {year}")

        for source in sources:
            if skip_download or source.source_id in failed:
                newer_version = warn_of_newer_version(extract_manager.get_archive_path(source))
                if newer_version is not None:
                    self.stdout.write(self.style.WARNING(newer_version))

        not_extracted: list[DataSource] = []
        if skip_extract:
            for source in sources:
                self._require_file_from_archive(
                    year,
                    source,
                    extract_manager.get_archive_path(source),
                    year_root=config.extract_dir,
                    replacement=self._base_download_root / str(year) / source.filename,
                )
        else:
            to_extract = [source for source in sources if download_manager.is_downloaded(source)]
            results = extract_manager.extract_batch(to_extract)
            extracted = {result.source.source_id for result in results if result.success}
            not_extracted = [source for source in sources if source.source_id not in extracted]
            for source in not_extracted:
                # Any files it has came from another archive, and the importer would read them.
                extract_manager.cleanup([source])
            if REQUIRED_SOURCE not in extracted:
                raise CommandError(f"Failed to extract Real Account Owner for {year}")

        hearings = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.HEARING_FILES)
        hearing_archive = extract_manager.get_archive_path(hearings)
        has_hearing_file = (config.extract_dir / HEARING_MEMBER).is_file()
        # A download that failed any way but a 404 does not show that HCAD has no file.
        hearing_download = failed.get(hearings.source_id)
        download_broke = hearing_download is not None and not hearing_download.not_found
        hearings_lost = []
        if download_broke and not has_hearing_file:
            hearings_lost.append("downloaded and no earlier archive can be used")
        for source in not_extracted:
            archive = extract_manager.get_archive_path(source)
            if archive.exists():
                hearings_lost.append(f"extracted from {archive}")
        if not hearings_lost and hearing_archive.exists() and not has_hearing_file:
            hearings_lost.append(
                f"read from {hearing_archive}, "
                f"which holds no {HEARING_MEMBER.name} at its top level"
            )
        if hearings_lost:
            stored = AssessmentHistory.objects.filter(county="harris", tax_year=year).exists()
            outcome = (
                f"skipped {year} and left its stored rows as they were"
                if stored
                else "importing the year without hearing values"
            )
            label = HISTORY_SOURCES[hearings.source_id].label
            self._operation.warnings.extend(
                f"{label} for {year} could not be {reason}; {outcome}" for reason in hearings_lost
            )
            if stored:
                return False

        for source_id, result in failed.items():
            label, member_path = HISTORY_SOURCES[source_id]
            archive = extract_manager.get_archive_path(result.source)
            if archive.exists() and (config.extract_dir / member_path).is_file():
                self._operation.warnings.append(
                    f"{label} for {year} could not be downloaded; "
                    f"using the earlier archive {archive}"
                )

        if not hearing_archive.exists() and not has_hearing_file and not download_broke:
            self._operation.evidence["years_without_hearing_file"].append(year)
            self.stdout.write(f"No hearing file for {year}; loading its certified values.")
        return True

    @staticmethod
    def _require_file_from_archive(
        year: int, source: DataSource, archive: Path, *, year_root: Path, replacement: Path
    ) -> None:
        """Refuse an extracted file that did not come from the archive beside it, if there is one.

        ``archive`` is this operation's own copy, which no later import reads, so an operator
        with an unreadable one is told to put a good copy at ``replacement``.
        """
        if not archive.exists():
            return
        label, member_path = HISTORY_SOURCES[source.source_id]
        extracted = year_root / member_path
        try:
            archived_digest = _member_digest(archive, member_path.name)
        except ZIP_READ_ERRORS as exc:
            raise CommandError(
                f"{label} for {year}: cannot check {extracted.name} against {archive}, "
                f"which cannot be read ({exc}). Put a readable copy at {replacement}, "
                "then import again."
            ) from exc
        extracted_digest = file_digest(extracted) if extracted.is_file() else None
        if extracted_digest != archived_digest:
            raise CommandError(
                f"{label} for {year}: the extracted files are not the ones in {archive}. "
                "Import without --skip-extract to load that archive."
            )

    @staticmethod
    def _history_sources() -> list[DataSource]:
        return [
            DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id) for source_id in HISTORY_SOURCES
        ]


def _member_digest(archive: Path, name: str) -> str | None:
    """Return the SHA-256 of the archive's member with exactly this name, if it holds one."""
    with zipfile.ZipFile(archive) as contents:
        if name not in contents.namelist():
            return None
        return ExtractManager.member_digest(contents, name)
