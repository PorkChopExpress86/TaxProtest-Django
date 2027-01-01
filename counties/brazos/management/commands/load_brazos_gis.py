"""CLI adapter for the Brazos GIS source stage."""

from django.core.management.base import BaseCommand

from counties.brazos.property_import import (
    PropertyImportMode,
    PropertyImportRequest,
    RefreshOptions,
    build_default_property_import,
)
from counties.common.import_disposition import ImportDispositionKind, disposition_for


class Command(BaseCommand):
    help = "Download and load BCAD's GIS parcel shapefile into PropertyAccount."

    def add_arguments(self, parser):
        parser.add_argument(
            "--year",
            type=int,
            help="PropertyAccount.tax_year to update. If omitted, the latest tax_year "
            "already present in PropertyAccount is used. A named year is loaded from the archive "
            "that BCAD lists for it, and otherwise BCAD's newest archive must be of the year to "
            "update.",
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
        disposition = disposition_for(result.operation_id, subject="Brazos GIS import")
        if disposition.kind is ImportDispositionKind.PREVIEWED:
            self.stdout.write(
                self.style.SUCCESS(
                    f"[dry-run] Brazos GIS recovery validated for tax_year={result.tax_year}."
                )
            )
            return
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"Brazos GIS recovery completed the property snapshot for "
                f"tax_year={result.tax_year}."
            )
        )
