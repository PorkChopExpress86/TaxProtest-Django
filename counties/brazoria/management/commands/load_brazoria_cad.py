"""CLI adapter for the Brazoria certified CAD source stage."""

from django.core.management.base import BaseCommand

from counties.brazoria.cad_refresh import CadRefreshStage
from counties.brazoria.management.commands._shared import (
    add_keep_extracted_argument,
    report_preview_or_held,
    warn_keep_extracted,
)
from counties.brazoria.property_import import (
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
    build_default_property_import,
)
from counties.common.import_audit import audited_operation
from counties.common.import_disposition import disposition_for


class Command(BaseCommand):
    help = "Scrape, download, extract, and ingest BCAD certified property data."

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            help="Target tax year (e.g., 2024). If omitted, the latest available is used.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-download even if the archive already exists on disk.",
        )
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Skip the scrape + download step (use the archive already on disk).",
        )
        parser.add_argument(
            "--skip-extract",
            action="store_true",
            help="Skip the extraction step (use already-extracted files).",
        )
        parser.add_argument(
            "--skip-ingest",
            action="store_true",
            help="Skip database staging (download + extract only).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log every action without writing to disk or the database.",
        )
        add_keep_extracted_argument(parser)

    def handle(self, *args, **options):
        warn_keep_extracted(self, options)
        stage = CadRefreshStage(self)
        refresh_options = RefreshOptions(
            tax_year=options.get("year"),
            force=options["force"],
            skip_download=options["skip_download"],
            skip_extract=options["skip_extract"],
            dry_run=options["dry_run"],
        )
        if options["skip_ingest"]:
            # Staged sources are retained under the operation's writer, never the shared root.
            with audited_operation(
                "brazoria", "cad_source_staging", requested_year=options.get("year")
            ):
                stage.prepare(refresh_options)
            self.stdout.write("Skipped ingest (--skip-ingest).")
            return

        result = build_default_property_import(self).run(
            PropertyImportRequest(mode=PropertyImportMode.CAD_RECOVERY, options=refresh_options)
        )
        disposition = disposition_for(result.operation_id, subject="Brazoria CAD import")
        if report_preview_or_held(
            self,
            disposition,
            f"[dry-run] Brazoria CAD recovery validated for tax_year={result.tax_year}.",
        ):
            return
        self.stdout.write(
            self.style.WARNING(
                f"Brazoria CAD recovery published a Partial property snapshot for "
                f"tax_year={result.tax_year} without the parcel layer. It has no coordinates and "
                "no state codes, so no comparables, protest reports or tax estimates. To get them "
                "back once BCAD offers the parcel layer, run load_brazoria_gis "
                f"--year {result.tax_year}, then approve and apply in Django admin the candidate "
                "that it prepares."
            )
        )
