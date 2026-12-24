"""Clean only managed sources whose recorded retirement is at least 90 days old."""

from django.core.management.base import BaseCommand

from counties.common.county_registry import registered_slugs
from counties.common.import_retention import cleanup_sources


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--county", choices=registered_slugs(), required=True)
        parser.add_argument("--actor", default="")
        parser.add_argument("--reason", required=True)

    def handle(self, *args, **options):
        operation = cleanup_sources(
            options["county"], actor=options["actor"], reason=options["reason"]
        )
        for warning in operation.warnings:
            self.stdout.write(self.style.WARNING(warning))
        self.stdout.write(f"Source cleanup operation: {operation.pk}; audit available in admin")
