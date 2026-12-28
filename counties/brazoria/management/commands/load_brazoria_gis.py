"""CLI adapter for the Brazoria parcel-layer source stage."""

from django.core.management.base import BaseCommand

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
from counties.common.import_disposition import disposition_for


class Command(BaseCommand):
    help = "Download and load BCAD's current parcel layer into PropertyAccount."

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            help="PropertyAccount.tax_year to update. If omitted, the latest tax_year "
            "already present in PropertyAccount is used.",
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
            help="Skip the extraction step (use an already-extracted shapefile).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log every action without writing to disk or the database.",
        )
        add_keep_extracted_argument(parser)

    def handle(self, *args, **options):
        warn_keep_extracted(self, options)
        result = build_default_property_import(self).run(
            PropertyImportRequest(
                mode=PropertyImportMode.GIS_RECOVERY,
                options=RefreshOptions(
                    tax_year=options.get("year"),
                    force=options["force"],
                    skip_download=options["skip_download"],
                    skip_extract=options["skip_extract"],
                    dry_run=options["dry_run"],
                ),
            )
        )
        disposition = disposition_for(result.operation_id, subject="Brazoria parcel-layer import")
        preview = (
            "[dry-run] Brazoria parcel-layer recovery validated for " f"tax_year={result.tax_year}."
        )
        if report_preview_or_held(self, disposition, preview):
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"Brazoria parcel-layer recovery completed the property snapshot for "
                f"tax_year={result.tax_year}."
            )
        )
