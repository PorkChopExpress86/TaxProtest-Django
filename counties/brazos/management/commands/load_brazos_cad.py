"""CLI adapter for the Brazos certified CAD source stage."""

from django.core.management.base import BaseCommand

from counties.brazos.cad_refresh import CadRefreshStage
from counties.brazos.property_import import (
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
    build_default_property_import,
)
from counties.common.import_audit import audited_operation
from counties.common.import_disposition import ImportDispositionKind, disposition_for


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
            help="Skip the database COPY step (download + extract only).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log every action without writing to disk or the database.",
        )
        parser.add_argument(
            "--keep-extracted",
            action="store_true",
            help=(
                "Accepted for compatibility; has no effect (a successful apply keeps its sources)."
            ),
        )

    def handle(self, *args, **options):
        if options["keep_extracted"]:
            self.stderr.write(
                self.style.WARNING(
                    "--keep-extracted has no effect: a successful apply always keeps its "
                    "extracted sources, and source retention decides when they are removed."
                )
            )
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
                "brazos", "cad_source_staging", requested_year=options.get("year")
            ):
                stage.prepare(refresh_options)
            self.stdout.write("Skipped ingest (--skip-ingest).")
            return

        result = build_default_property_import(self).run(
            PropertyImportRequest(mode=PropertyImportMode.CAD_RECOVERY, options=refresh_options)
        )
        disposition = disposition_for(result.operation_id, subject="Brazos CAD import")
        if disposition.kind is ImportDispositionKind.PREVIEWED:
            self.stdout.write(
                self.style.SUCCESS(
                    f"[dry-run] Brazos CAD recovery validated for tax_year={result.tax_year}."
                )
            )
            return
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return
        self.stdout.write(
            self.style.WARNING(
                f"Brazos CAD recovery published a Partial property snapshot for "
                f"tax_year={result.tax_year} without year-matched GIS. It has no coordinates, "
                "state codes, living areas, years built or class codes, so no comparables, protest "
                "reports or tax estimates. To get them back once BCAD offers a GIS layer of "
                f"{result.tax_year}, run load_brazos_gis --year {result.tax_year}, then approve "
                "and apply in Django admin the candidate that it prepares. Without "
                "--skip-download that command takes only BCAD's newest layer and fails when it is "
                "of another year: for an older year, add --skip-download and have that year's GIS "
                "archive on disk. If BCAD has only a GIS layer of an earlier year, "
                "enrich_brazos_coordinates with --apply can take the coordinates, and nothing "
                "else, from that one. Once the candidate or these coordinates are applied, run "
                "enrich_brazos_address_points with --apply again: the positions and living areas "
                "that it had added are lost too."
            )
        )
