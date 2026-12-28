"""Publish a complete Brazoria certified-roll and current parcel-layer snapshot."""

from django.core.management.base import BaseCommand

from counties.brazoria.management.commands._shared import (
    add_keep_extracted_argument,
    report_preview_or_held,
    warn_keep_extracted,
)
from counties.brazoria.property_import import RefreshOptions, build_default_refresh
from counties.common.import_disposition import disposition_for


class Command(BaseCommand):
    """Coordinate certified-roll replacement and parcel-layer enrichment atomically."""

    help = (
        "Refresh Brazoria certified-roll and current parcel-layer data as an "
        "atomic property snapshot."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            help="Tax year to refresh. Defaults to the year discovered from the CAD archive.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-download both source archives even when local copies exist.",
        )
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Use retained local source archives instead of downloading either source.",
        )
        parser.add_argument(
            "--skip-extract",
            action="store_true",
            help="Use retained extracted certified-roll and parcel-layer source files.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Select and validate both source snapshots without database writes or cleanup.",
        )
        add_keep_extracted_argument(parser)

    def handle(self, *args, **options):
        warn_keep_extracted(self, options)
        result = build_default_refresh(self).run(
            RefreshOptions(
                tax_year=options.get("year"),
                force=options["force"],
                skip_download=options["skip_download"],
                skip_extract=options["skip_extract"],
                dry_run=options["dry_run"],
            )
        )
        disposition = disposition_for(result.operation_id, subject="Brazoria annual import")
        if report_preview_or_held(
            self,
            disposition,
            f"[dry-run] Brazoria annual refresh validated for tax_year={result.tax_year}.",
        ):
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"Brazoria annual refresh complete for tax_year={result.tax_year}: "
                f"CAD {sum(result.cad.metrics.values())} rows, "
                f"Parcel layer {result.gis.metrics.get('matched', 0)} rows enriched."
            )
        )
