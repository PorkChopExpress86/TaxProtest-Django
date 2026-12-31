"""Management command to run complete data import via the modern ETL pipeline.

Usage:
    python manage.py import_all_data [--skip-download] [--skip-property]
                                     [--skip-building] [--skip-gis]

``--skip-gis`` is refused when property values and buildings are both loaded.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from counties.common.import_disposition import ImportDispositionKind, disposition_for
from counties.harris.etl_pipeline import (
    HarrisApply,
    HarrisExtractionMode,
    HarrisFailurePolicy,
    HarrisImportPlan,
    HarrisImportRequest,
    run_harris_import,
)
from counties.harris.management.commands._force_download import (
    acquisition_mode,
    add_force_download_argument,
)
from counties.harris.management.commands._stored_warnings import write_stored_warnings


class Command(BaseCommand):
    help = (
        "Run complete data import via the authoritative modern ETL pipeline. A candidate that "
        "qualifies is published at once; any other is held for review. To review the candidate "
        "before it is published, use etl_pipeline run --prepare-only instead, which imports every "
        "stage unless you give it --scope."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Skip downloading (use already-downloaded archives)",
        )
        add_force_download_argument(parser)
        parser.add_argument(
            "--skip-extract",
            action="store_true",
            help="Skip archive extraction (use already-extracted files)",
        )
        parser.add_argument(
            "--skip-property",
            action="store_true",
            help="Skip property records import",
        )
        parser.add_argument(
            "--skip-building",
            action="store_true",
            help="Skip building data import",
        )
        parser.add_argument(
            "--skip-gis",
            action="store_true",
            help=(
                "Skip GIS data import. Refused when property values and buildings are both loaded, "
                "because every home would lose its coordinates"
            ),
        )
        parser.add_argument(
            "--skip-contract-validation",
            action="store_true",
            help=(
                "Skip the Harris completeness check. The other checks still decide whether the "
                "candidate is published or held for review. Replays and recovery of the candidate "
                "also skip the completeness check."
            ),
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
        include_property = not options["skip_property"]
        include_building = not options["skip_building"]
        include_gis = not options["skip_gis"]

        if not any([include_property, include_building, include_gis]):
            raise CommandError("Nothing to import: all import stages were skipped.")
        # Without buildings the import ends blocked anyway, so the advice below would not help.
        if include_property and include_building and not include_gis:
            raise CommandError(
                "Nothing was imported: --skip-gis would leave every home without coordinates, "
                "comparables and protest reports, because loading property values replaces every "
                "property row. Run the import without --skip-gis. If the parcels on disk are "
                "missing or of another year, leave out --skip-download and --skip-extract too. "
                "To load only buildings beside the published property values, add --skip-property."
            )

        plan = HarrisImportPlan.from_stage_flags(
            include_property=include_property,
            include_building=include_building,
            include_gis=include_gis,
        )
        self.stdout.write(self.style.SUCCESS("=" * 70))
        self.stdout.write(self.style.SUCCESS("COMPLETE DATA IMPORT (MODERN ETL)"))
        self.stdout.write(self.style.SUCCESS("=" * 70))

        request = HarrisImportRequest(
            plan=plan,
            acquisition=acquisition_mode(options),
            extraction=(
                HarrisExtractionMode.REUSE_EXTRACTED
                if options["skip_extract"]
                else HarrisExtractionMode.EXTRACT
            ),
            load=HarrisApply(
                validate_completeness=not options["skip_contract_validation"],
            ),
            failure_policy=HarrisFailurePolicy.STRICT,
        )
        result = run_harris_import(request)

        self.stdout.write("")
        self.stdout.write(self.style.WARNING("Pipeline Results:"))
        self.stdout.write(f"  Status: {result.status.value}")
        self.stdout.write(f"  Duration: {result.duration:.1f}s")

        for stage, stage_result in result.stages.items():
            status = self.style.SUCCESS("✓") if stage_result.success else self.style.ERROR("✗")
            self.stdout.write(f"  {status} {stage.value}: {stage_result.duration:.1f}s")
            if stage_result.error:
                self.stdout.write(self.style.ERROR(f"      Error: {stage_result.error}"))

        printed_errors = result.errors[:10]
        write_stored_warnings(self, result.operation_id, printed_errors=printed_errors)
        if printed_errors:
            self.stdout.write("")
            self.stdout.write(self.style.ERROR("Errors:"))
            for error in printed_errors:
                self.stdout.write(self.style.ERROR(f"  - {error}"))

        disposition = disposition_for(result.operation_id, subject="Harris import")
        # A strict run never ends incomplete, so it keeps failing if one ever does.
        if disposition.kind is ImportDispositionKind.FAILED or disposition.incomplete:
            raise CommandError("Authoritative modern ETL import failed")
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS("Authoritative modern ETL import completed successfully.")
        )
