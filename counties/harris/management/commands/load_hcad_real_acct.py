from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.common.import_disposition import ImportDispositionKind, disposition_for
from counties.harris.etl_pipeline import (
    HarrisAcquisitionMode,
    HarrisApply,
    HarrisExtractionMode,
    HarrisImportPlan,
    HarrisImportRequest,
    run_harris_import,
)
from counties.harris.etl_pipeline.orchestrator import HarrisPropertyFile
from counties.harris.source_catalog import REAL_ACCT_MEMBER_PATH


def default_real_acct_path() -> Path:
    """Return the catalog's property member under the configured extract root."""
    return Path(settings.HCAD_EXTRACT_DIR) / REAL_ACCT_MEMBER_PATH


class Command(BaseCommand):
    help = (
        "Load HCAD Real Account (real_acct.txt) into PropertyRecord table. A candidate that "
        "qualifies is published at once; any other is held for review. To review a candidate "
        "before it is published, use etl_pipeline run --prepare-only instead: a full import that "
        "uses HCAD's downloaded files, not a file you name."
    )

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument(
            "filepath",
            nargs="?",
            help="Path to real_acct.txt (default: its HCAD source catalog path under "
            "HCAD_EXTRACT_DIR)",
        )
        parser.add_argument("--chunk", type=int, default=5000, help="Bulk insert chunk size")
        parser.add_argument(
            "--limit", type=int, default=None, help="Limit number of rows to insert (for testing)"
        )
        parser.add_argument(
            "--truncate",
            action="store_true",
            default=True,
            help="Truncate table before import (default: True)",
        )
        parser.add_argument(
            "--no-truncate",
            action="store_true",
            help="Do NOT truncate table before import (append to existing data)",
        )
        parser.add_argument(
            "--no-refresh-readiness",
            action="store_true",
            help="Skip readiness recomputation after property import",
        )

    def handle(self, *args, **options):
        if options.get("filepath"):
            filepath = Path(options["filepath"])
        else:
            filepath = default_real_acct_path()
        if not filepath.is_absolute():
            filepath = Path(settings.BASE_DIR) / filepath
        if not filepath.exists():
            raise CommandError(f"File not found: {filepath}")
        result = run_harris_import(
            HarrisImportRequest(
                plan=HarrisImportPlan.from_legacy_scope("property-only"),
                acquisition=HarrisAcquisitionMode.REUSE_DOWNLOADED,
                extraction=HarrisExtractionMode.REUSE_EXTRACTED,
                load=HarrisApply(
                    refresh_readiness=not options.get("no_refresh_readiness"),
                    validate_completeness=False,
                ),
                property_file=HarrisPropertyFile(
                    path=filepath,
                    append=options.get("no_truncate", False),
                    limit=options.get("limit"),
                    batch_size=options["chunk"],
                ),
                actor=options["actor"],
                origin="command",
            )
        )
        disposition = disposition_for(result.operation_id, subject="Harris import")
        # A strict run never ends incomplete, so it keeps failing if one ever does.
        if disposition.kind is ImportDispositionKind.HELD and not disposition.incomplete:
            self.stdout.write(self.style.WARNING(disposition.notice))
            return
        summary = (
            f"Status: {result.status.value}; applied: {result.wrote_data}; "
            f"operation: {result.operation_id}; candidate: {result.candidate_id}."
        )
        if disposition.kind is ImportDispositionKind.FAILED or disposition.incomplete:
            self.stdout.write(f"{summary} Review in Django admin /admin/data/importcandidate/.")
            raise CommandError("Property source import failed: " + "; ".join(result.errors))
        self.stdout.write(summary)
