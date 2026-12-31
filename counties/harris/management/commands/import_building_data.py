"""Compatibility command for building imports through the Harris ETL pipeline."""

from django.core.management.base import BaseCommand, CommandError

from counties.common.import_disposition import ImportDispositionKind
from counties.harris.etl_pipeline import HarrisImportPlan
from counties.harris.management.commands._stored_warnings import write_stored_warnings
from counties.harris.tasks_new import _run_authoritative_import, run_etl_pipeline


class Command(BaseCommand):
    help = (
        "Import Harris building data through the authoritative translated-row pipeline. A "
        "candidate that qualifies is published at once; any other is held for review. To review "
        "the candidate before it is published, use etl_pipeline run --prepare-only --scope "
        "building-only instead, which imports no GIS coordinates."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--async",
            action="store_true",
            help="Run the import asynchronously via Celery (default is synchronous)",
        )
        parser.add_argument(
            "--skip-download",
            action="store_true",
            help="Skip downloading and extracting; use existing files",
        )
        parser.add_argument(
            "--with-gis",
            action="store_true",
            help="Also import GIS coordinate data after the building import",
        )
        parser.add_argument(
            "--no-refresh-readiness",
            action="store_true",
            help=(
                "Skip recomputing data-ready flags after the building and GIS stages. Stale "
                "flags fail the completeness check, so this requires --skip-contract-validation."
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

    def handle(self, *args, **options):
        if options["no_refresh_readiness"] and not options["skip_contract_validation"]:
            raise CommandError(
                "--no-refresh-readiness leaves data-ready flags stale, and stale flags fail the "
                "Harris completeness check's readiness rule. To run without the check, also pass "
                "--skip-contract-validation."
            )
        plan = HarrisImportPlan.from_stage_flags(
            include_property=False,
            include_building=True,
            include_gis=options["with_gis"],
        )
        skip_download = options["skip_download"]
        refresh_readiness = not options["no_refresh_readiness"]
        validate_completeness = not options["skip_contract_validation"]

        if options["async"]:
            self.stdout.write(self.style.SUCCESS("Sending authoritative import to Celery..."))
            task = run_etl_pipeline.delay(
                skip_download=skip_download,
                skip_extract=skip_download,
                scope=plan.legacy_scope,
                strict=True,
                refresh_readiness=refresh_readiness,
                validate_contract=validate_completeness,
            )
            self.stdout.write(self.style.SUCCESS("Task queued successfully!"))
            self.stdout.write(self.style.SUCCESS(f"Task ID: {task.id}"))
            self.stdout.write(self.style.SUCCESS("Monitor with: docker compose logs -f worker"))
            return

        self.stdout.write(self.style.SUCCESS("Starting authoritative building data import..."))
        result, disposition = _run_authoritative_import(
            task_instance=None,
            skip_download=skip_download,
            skip_extract=skip_download,
            skip_load=False,
            data_year=None,
            strict=True,
            plan=plan,
            refresh_readiness=refresh_readiness,
            validate_contract=validate_completeness,
        )
        # A failed run has raised by now, so there are no errors to print.
        write_stored_warnings(self, result["operation_id"], printed_errors=())
        if disposition.ready_homes:
            self.stdout.write(disposition.ready_homes)
        if disposition.kind is ImportDispositionKind.HELD:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return
        self.stdout.write(
            self.style.SUCCESS(f"Authoritative building import completed ({result['status']}).")
        )
