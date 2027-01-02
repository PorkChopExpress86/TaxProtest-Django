"""
Management command for ETL pipeline operations.

Usage:
    python manage.py etl_pipeline --help
    python manage.py etl_pipeline download
    python manage.py etl_pipeline extract
    python manage.py etl_pipeline run
    python manage.py etl_pipeline status
"""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from counties.common.import_disposition import ImportDispositionKind, disposition_for
from counties.harris.etl_pipeline import (
    DownloadManager,
    ETLConfig,
    ExtractManager,
    HarrisApply,
    HarrisExtractionMode,
    HarrisFailurePolicy,
    HarrisImportPlan,
    HarrisImportRequest,
    HarrisLoadIntent,
    HarrisPrepare,
    HarrisPreview,
    InvalidHarrisImportRequest,
    resolve_data_year,
    run_harris_import,
)
from counties.harris.etl_pipeline.download import DownloadResult
from counties.harris.hcad_files import (
    DownloadInProgress,
    HcadFileNotOffered,
    ensure_download_dir,
    sole_download,
)
from counties.harris.management.commands._force_download import (
    acquisition_mode,
    add_force_download_argument,
)
from counties.harris.management.commands._stored_warnings import write_stored_warnings
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG

#: The commands that change the same files as ``download_hcad``, and so take its lock.
FILE_COMMANDS = frozenset({"download", "extract", "cleanup"})


class Command(BaseCommand):
    help = "Run ETL pipeline operations for HCAD data import"

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest="command", help="ETL command to run")

        # Download command
        download_parser = subparsers.add_parser("download", help="Download HCAD data files")
        download_parser.add_argument(
            "--all",
            action="store_true",
            help="Download all sources including optional ones",
        )
        download_parser.add_argument(
            "--source",
            type=str,
            help="Download a specific source by name",
        )
        download_parser.add_argument(
            "--year",
            type=int,
            help="Data year (default: current year)",
        )
        download_parser.add_argument(
            "--exact-year",
            action="store_true",
            help=(
                "Take only the file of the year asked for, never the year before's. When HCAD does "
                "not have it, fail, and remove the source's zip and extracted folder that are on "
                "the disk, which an import could take for that year's. Needs --source."
            ),
        )
        add_force_download_argument(download_parser)

        # Extract command
        extract_parser = subparsers.add_parser("extract", help="Extract downloaded archives")
        extract_parser.add_argument(
            "--source",
            type=str,
            help="Extract a specific source by name",
        )
        extract_parser.add_argument(
            "--validate",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Validate archives before extraction (default: True)",
        )

        # Run command (full pipeline)
        run_parser = subparsers.add_parser(
            "run",
            help="Run the full ETL pipeline, and publish its candidate if it qualifies",
            # The help above shows only in the parent command's list.
            description=(
                "Run the full ETL pipeline. A candidate that qualifies is published at once; any "
                "other is held for review. To review the candidate before it is published, use "
                "--prepare-only."
            ),
        )
        run_parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Skip download stage (use existing files)",
        )
        add_force_download_argument(run_parser)
        run_parser.add_argument(
            "--skip-extract",
            action="store_true",
            help="Skip extract stage (use existing extracted files)",
        )
        run_parser.add_argument(
            "--skip-load",
            action="store_true",
            help="Skip load stage (dry run for transform)",
        )
        run_parser.add_argument(
            "--year",
            type=int,
            help=(
                "Data year (default: the published source year for a building or GIS import, "
                "otherwise ETL_DATA_YEAR, then the current year)"
            ),
        )
        run_parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Transform-only feasibility run (no database writes or readiness refresh)",
        )
        run_parser.add_argument(
            "--prepare-only",
            action="store_true",
            help=(
                "Stop at a prepared candidate instead of publishing it. Review it in Django admin "
                "under Import candidates, and apply it there unless it is blocked, as a "
                "property-only one normally is. Cannot be combined with --dry-run or --skip-load, "
                "which prepare no candidate."
            ),
        )
        run_parser.add_argument(
            "--scope",
            choices=["full", "building-only", "gis-only", "property-only"],
            default="full",
            help="Execution scope (default: full)",
        )
        strict_group = run_parser.add_mutually_exclusive_group()
        strict_group.add_argument(
            "--strict",
            dest="strict",
            action="store_true",
            default=True,
            help="Fail the run on required source or completeness contract gaps (default)",
        )
        strict_group.add_argument(
            "--allow-partial",
            dest="strict",
            action="store_false",
            help="Allow partial completion for debugging",
        )
        run_parser.add_argument(
            "--property-only",
            action="store_true",
            help="Deprecated alias for --scope property-only",
        )
        run_parser.add_argument(
            "--gis-only",
            action="store_true",
            help="Deprecated alias for --scope gis-only",
        )

        # Status command
        status_parser = subparsers.add_parser("status", help="Show pipeline status")
        status_parser.add_argument(
            "--json",
            action="store_true",
            help="Output status as JSON",
        )

        # Cleanup command
        cleanup_parser = subparsers.add_parser("cleanup", help="Clean up temporary files")
        cleanup_parser.add_argument(
            "--downloads",
            action="store_true",
            help="Remove downloaded ZIP files, also unfinished ones (.zip.part)",
        )
        cleanup_parser.add_argument(
            "--extracts",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Remove extracted files, also unfinished folders (.partial) (default: True)",
        )

        # List command
        subparsers.add_parser("list", help="List available data sources")

    def handle(self, *args, **options):
        command = options.get("command")

        if not command:
            self.print_help("manage.py", "etl_pipeline")
            return

        if command not in FILE_COMMANDS:
            self._run_command(command, options)
            return

        try:
            # Before the configuration is built, because that creates missing folders.
            with sole_download(Path(ensure_download_dir())):
                self._run_command(command, options)
        except DownloadInProgress as exc:
            raise CommandError(str(exc)) from exc

    def _run_command(self, command: str, options: dict) -> None:
        # Build configuration
        config = ETLConfig.from_env()

        # Route to appropriate handler
        if command == "download":
            self.handle_download(config, options)
        elif command == "extract":
            self.handle_extract(config, options)
        elif command == "run":
            self.handle_run(config, options)
        elif command == "status":
            self.handle_status(config, options)
        elif command == "cleanup":
            self.handle_cleanup(config, options)
        elif command == "list":
            self.handle_list(config, options)
        else:
            raise CommandError(f"Unknown command: {command}")

    def handle_download(self, config: ETLConfig, options: dict):
        """Handle download command."""
        exact_year = options["exact_year"]
        if exact_year and not options.get("source"):
            raise CommandError("--exact-year needs --source, because it can remove files.")
        if options["force_download"]:
            config.download.skip_if_unchanged = False
        data_year = self._data_year(options)
        self.stdout.write(self.style.WARNING(f"Starting download (year={data_year})..."))

        manager = DownloadManager(config, data_year=data_year, exact_year=exact_year)

        # Determine which sources to download
        if options.get("source"):
            source = self._source_by_name(options["source"])
            if not source:
                raise CommandError(f"Unknown source: {options['source']}")
            sources = [source]
        elif options.get("all"):
            sources = DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()
        else:
            sources = DEFAULT_HCAD_SOURCE_CATALOG.required_sources()

        self.stdout.write(f"Downloading {len(sources)} source(s)...")

        results = manager.download_batch(sources)

        # Report results
        success = sum(1 for r in results if r.success)
        failed = len(results) - success
        total_bytes = sum(r.bytes_downloaded for r in results)

        for result in results:
            if result.success:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  ✓ {result.source.name}: {result.bytes_downloaded:,} bytes "
                        f"({result.source_url})"
                    )
                )
            else:
                self.stdout.write(
                    self.style.ERROR(
                        f"  ✗ {result.source.name}: {result.error} ({result.source_url})"
                    )
                )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Download complete: {success}/{len(results)} succeeded, "
                f"{total_bytes:,} bytes total"
            )
        )

        if exact_year and failed:
            (result,) = results
            raise self._exact_year_failure(config, manager, result, data_year)
        if failed > 0:
            raise CommandError(f"{failed} download(s) failed")

    @staticmethod
    def _exact_year_failure(
        config: ETLConfig, manager: DownloadManager, result: DownloadResult, data_year: int
    ) -> CommandError:
        """Say why the year's file was not downloaded; when HCAD has none, remove local files."""
        wanted = f"{result.source.name} for {data_year}"
        if not result.not_found:
            return CommandError(
                f"{wanted} could not be downloaded. Any files of it on the disk were there before."
            )
        manager.cleanup([result.source])
        ExtractManager(config).cleanup([result.source])
        return HcadFileNotOffered(
            f"HCAD does not have {wanted}. {result.source.filename} and the folder extracted from "
            "it are removed if they were on the disk, because nothing shows that they are that "
            "year's."
        )

    def handle_extract(self, config: ETLConfig, options: dict):
        """Handle extract command."""
        self.stdout.write(self.style.WARNING("Starting extraction..."))

        config.extract.validate_archive = bool(options.get("validate", True))
        manager = ExtractManager(config)

        # Determine which sources to extract
        if options.get("source"):
            source = self._source_by_name(options["source"])
            if not source:
                raise CommandError(f"Unknown source: {options['source']}")
            sources = [source]
        else:
            sources = DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()

        # Filter to downloaded sources only
        download_manager = DownloadManager(config, data_year=self._data_year(options))
        sources = [s for s in sources if download_manager.is_downloaded(s)]

        if not sources:
            raise CommandError("No downloaded archives found. Run download first.")

        self.stdout.write(f"Extracting {len(sources)} archive(s)...")

        results = manager.extract_batch(sources)

        # Report results
        success = sum(1 for r in results if r.success)
        total_files = sum(len(r.files_extracted) for r in results)

        for result in results:
            if result.success:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  ✓ {result.source.name}: {len(result.files_extracted)} files"
                    )
                )
            else:
                self.stdout.write(self.style.ERROR(f"  ✗ {result.source.name}: {result.error}"))

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Extraction complete: {success}/{len(results)} succeeded, "
                f"{total_files} files extracted"
            )
        )

        failed = len(results) - success
        if failed > 0:
            raise CommandError(f"{failed} extraction(s) failed")

    def handle_run(self, config: ETLConfig, options: dict):
        """Handle run command (full pipeline)."""
        preview = bool(options.get("skip_load") or options.get("dry_run"))
        prepare_only = bool(options.get("prepare_only"))
        if preview and prepare_only:
            raise CommandError(
                "--prepare-only cannot be combined with --dry-run or --skip-load, which prepare "
                "no candidate."
            )
        scope = options.get("scope", "full")
        if options.get("property_only"):
            scope = "property-only"
        elif options.get("gis_only"):
            scope = "gis-only"
        plan = HarrisImportPlan.from_legacy_scope(scope)

        try:
            data_year = resolve_data_year(plan, options.get("year"))
        except InvalidHarrisImportRequest as exc:
            raise CommandError(str(exc)) from exc
        load: HarrisLoadIntent
        if preview:
            load = HarrisPreview()
        elif prepare_only:
            load = HarrisPrepare()
        else:
            load = HarrisApply()
        self.stdout.write(
            self.style.WARNING(
                f"Starting ETL pipeline (year={data_year}, "
                f"dry_run={preview}, plan={plan.legacy_scope}, "
                f'strict={options.get("strict", True)})...'
            )
        )

        request = HarrisImportRequest(
            plan=plan,
            data_year=data_year,
            acquisition=acquisition_mode(options),
            extraction=(
                HarrisExtractionMode.REUSE_EXTRACTED
                if options.get("skip_extract")
                else HarrisExtractionMode.EXTRACT
            ),
            load=load,
            failure_policy=(
                HarrisFailurePolicy.STRICT
                if options.get("strict", True)
                else HarrisFailurePolicy.BEST_EFFORT
            ),
        )
        result = run_harris_import(request)

        # Report results
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("Pipeline Results:"))
        self.stdout.write(f"  Status: {result.status.value}")
        self.stdout.write(f"  Duration: {result.duration:.1f}s")

        for stage, stage_result in result.stages.items():
            status = self.style.SUCCESS("✓") if stage_result.success else self.style.ERROR("✗")
            self.stdout.write(f"  {status} {stage.value}: {stage_result.duration:.1f}s")
            if stage_result.error:
                self.stdout.write(self.style.ERROR(f"      Error: {stage_result.error}"))

        printed_errors = result.errors[:5]
        write_stored_warnings(self, result.operation_id, printed_errors=printed_errors)
        if printed_errors:
            self.stdout.write("")
            self.stdout.write(self.style.ERROR("Errors:"))
            for error in printed_errors:
                self.stdout.write(self.style.ERROR(f"  - {error}"))

        disposition = disposition_for(result.operation_id, subject="Harris import")
        # A strict run never ends incomplete, so it keeps failing if one ever does.
        strict = options.get("strict", True)
        if disposition.kind is ImportDispositionKind.FAILED or (strict and disposition.incomplete):
            raise CommandError("Pipeline execution failed")
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return

        self.stdout.write("")
        if disposition.incomplete:
            self.stdout.write(self.style.WARNING("Pipeline completed with partial results."))
        else:
            self.stdout.write(self.style.SUCCESS("Pipeline completed successfully!"))

    def handle_status(self, config: ETLConfig, options: dict):
        """Handle status command."""
        data_year = self._data_year(options)
        download_manager = DownloadManager(config, data_year=data_year)
        extract_manager = ExtractManager(config)

        status = {
            "config": {
                "data_year": data_year,
                "download_dir": str(config.download_dir),
                "extract_dir": str(config.extract_dir),
            },
            "sources": [],
        }

        for source in DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources():
            source_status = {
                "name": source.name,
                "required": source.required,
                "downloaded": download_manager.is_downloaded(source),
                "extracted": extract_manager.is_extracted(source),
            }
            status["sources"].append(source_status)

        if options.get("json"):
            self.stdout.write(json.dumps(status, indent=2))
        else:
            self.stdout.write(self.style.WARNING("ETL Pipeline Status"))
            self.stdout.write(f"  Data Year: {data_year}")
            self.stdout.write(f"  Download Dir: {config.download_dir}")
            self.stdout.write(f"  Extract Dir: {config.extract_dir}")
            self.stdout.write("")
            self.stdout.write("Sources:")

            for s in status["sources"]:
                downloaded = self.style.SUCCESS("✓") if s["downloaded"] else self.style.ERROR("✗")
                extracted = self.style.SUCCESS("✓") if s["extracted"] else self.style.ERROR("✗")
                required = "*" if s["required"] else " "
                self.stdout.write(
                    f'  {required} {s["name"]}: downloaded={downloaded} extracted={extracted}'
                )

    def handle_cleanup(self, config: ETLConfig, options: dict):
        """Handle cleanup command."""
        self.stdout.write(self.style.WARNING("Cleaning up..."))

        sources = DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()
        if options.get("downloads", False):
            DownloadManager(config, data_year=self._data_year(options)).cleanup(sources=sources)
        if options.get("extracts", True):
            ExtractManager(config).cleanup(sources=sources)

        self.stdout.write(self.style.SUCCESS("Cleanup complete!"))

    def handle_list(self, config: ETLConfig, options: dict):
        """Handle list command."""
        self.stdout.write(self.style.WARNING("Available Data Sources:"))
        self.stdout.write("")

        data_year = self._data_year(options)
        for source in DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources():
            required = self.style.SUCCESS("[required]") if source.required else "[optional]"
            self.stdout.write(f"  {source.name} {required}")
            self.stdout.write(f"    Type: {source.source_type.value}")
            self.stdout.write(f"    URL: {source.get_url(data_year)}")
            self.stdout.write(f"    Filename: {source.filename}")
            self.stdout.write("")

    @staticmethod
    def _data_year(options: dict) -> int:
        raw_year = options.get("year") or os.getenv("ETL_DATA_YEAR") or datetime.now().year
        try:
            year = int(raw_year)
        except (TypeError, ValueError) as exc:
            raise CommandError(f"Invalid data year: {raw_year}") from exc
        if year < 2000:
            raise CommandError(f"Data year must be >= 2000, got {year}")
        return year

    @staticmethod
    def _source_by_name(name: str):
        normalized = name.lower()
        return next(
            (
                source
                for source in DEFAULT_HCAD_SOURCE_CATALOG.ordered_sources()
                if source.name.lower() == normalized
            ),
            None,
        )
