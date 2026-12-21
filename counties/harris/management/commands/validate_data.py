"""Print the Harris completeness check for the published data.

The Harris completeness check (``counties.harris.etl_pipeline.completeness``) holds the
rule. This command judges the published data with it; a Harris import judges its
candidate's staged tables with the same rule before publication.

Usage:
    python manage.py validate_data
    python manage.py validate_data --verbose
    python manage.py validate_data --skip-building-checks --skip-gis-checks
"""

from __future__ import annotations

from collections.abc import Callable

from django.core.management.base import BaseCommand, CommandError

from counties.harris.etl_pipeline.completeness import (
    CompletenessLineLevel,
    check_harris_completeness,
)
from counties.harris.etl_pipeline.import_plan import ALL_IMPORT_STAGES, HarrisImportPlan
from counties.harris.source_catalog import HarrisImportStage


class Command(BaseCommand):
    """Print the Harris completeness check for the published data and fail on a failure."""

    help = (
        "Run the Harris completeness check against the published data and report issues. "
        "A Harris import runs the same check against its candidate before publication."
    )

    def add_arguments(self, parser) -> None:  # type: ignore[override]
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Show detailed output for each check.",
        )
        parser.add_argument(
            "--skip-building-checks",
            action="store_true",
            help="Skip active-building and room-count completeness checks.",
        )
        parser.add_argument(
            "--skip-gis-checks",
            action="store_true",
            help="Skip GIS coordinate completeness checks.",
        )

    def handle(self, *args, **options) -> None:  # type: ignore[override]
        stages = set(ALL_IMPORT_STAGES)
        if options["skip_building_checks"]:
            stages.discard(HarrisImportStage.BUILDING)
        if options["skip_gis_checks"]:
            stages.discard(HarrisImportStage.GIS)

        report = check_harris_completeness(
            HarrisImportPlan(frozenset(stages)), verbose=options["verbose"]
        )

        styles: dict[CompletenessLineLevel, Callable[[str], str]] = {
            CompletenessLineLevel.HEADING: self.style.SUCCESS,
            CompletenessLineLevel.PASS: self.style.SUCCESS,
            CompletenessLineLevel.WARNING: self.style.WARNING,
            CompletenessLineLevel.FAILURE: self.style.ERROR,
            CompletenessLineLevel.PLAIN: str,
        }
        for line in report.lines:
            self.stdout.write(styles[line.level](line.text))

        if not report.passed:
            raise CommandError(report.failure_text)
