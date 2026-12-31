"""Publish a complete, year-matched Brazos property snapshot."""

from django.core.management.base import BaseCommand

from counties.brazos.property_import import (
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
    build_default_property_import,
)
from counties.common.import_disposition import ImportDispositionKind, disposition_for


class Command(BaseCommand):
    """Coordinate certified CAD replacement and GIS enrichment atomically."""

    help = (
        "Refresh Brazos CAD and GIS data for one source-matched year as an "
        "atomic property snapshot."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            help="Tax year to refresh, from the CAD and GIS archives that BCAD lists for it. "
            "Defaults to the year of BCAD's newest CAD archive, and BCAD's newest GIS archive "
            "must then be of that year too.",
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
            help="Use retained extracted CAD and GIS source files.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Select and validate both source snapshots without database writes or cleanup.",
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
        result = build_default_property_import(self).run(
            PropertyImportRequest(
                mode=PropertyImportMode.ANNUAL,
                options=RefreshOptions(
                    tax_year=options.get("year"),
                    force=options["force"],
                    skip_download=options["skip_download"],
                    skip_extract=options["skip_extract"],
                    dry_run=options["dry_run"],
                ),
            )
        )
        disposition = disposition_for(result.operation_id, subject="Brazos annual import")
        if disposition.kind is ImportDispositionKind.PREVIEWED:
            self.stdout.write(
                self.style.SUCCESS(
                    f"[dry-run] Brazos annual refresh validated for tax_year={result.tax_year}."
                )
            )
            return
        if result.carried_positions and result.carried_positions["placed"]:
            counts = "; ".join(f"{name}={n}" for name, n in result.carried_positions.items())
            self.stdout.write(f"Positions kept from the published data: {counts}")
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return
        # Both are None when the publication committed and only reading it back failed.
        cad_rows = sum(result.cad.metrics.values()) if result.cad else 0
        gis_rows = result.gis.metrics.get("matched", 0) if result.gis else 0
        self.stdout.write(
            self.style.SUCCESS(
                f"Brazos annual refresh complete for tax_year={result.tax_year}: "
                f"CAD {cad_rows} rows, GIS {gis_rows} rows enriched."
            )
        )
