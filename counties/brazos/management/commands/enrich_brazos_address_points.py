"""CLI adapter for the measurement of Address-point enrichment."""

from django.core.management.base import BaseCommand, CommandError

from counties.brazos.address_point_enrichment import (
    AddressPointEnrichmentReport,
    AddressPointEnrichmentRequest,
    BrazosAddressPointEnrichment,
    InvalidAddressPointEnrichmentRequest,
)
from counties.brazos.address_points import AddressPointSourceError


class Command(BaseCommand):
    help = (
        "Measure how many of the Brazos properties without coordinates that own a residential "
        "improvement the county's 911 address points can place. This changes no property."
    )

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument(
            "--year", type=int, required=True, help="Tax year of the published property snapshot."
        )

    def handle(self, *args, **options):
        request = AddressPointEnrichmentRequest(
            target_year=options["year"], actor=options["actor"], origin="command"
        )
        try:
            report = BrazosAddressPointEnrichment(reporter=self).analyze(request)
        except (AddressPointSourceError, InvalidAddressPointEnrichmentRequest) as exc:
            raise CommandError(str(exc)) from exc
        self._write_report(report)
        self.stdout.write(self.style.WARNING("Analysis complete; no property was changed."))

    def _write_report(self, report: AddressPointEnrichmentReport) -> None:
        counts = {
            "source_year": report.source.source_year,
            "target_year": report.target_year,
            "points_read": report.source.points_read,
            "points_without_position": report.source.points_without_position,
            "eligible_accounts": len(report.matches),
            "placed_accounts": report.placed_accounts,
            **report.placed,
            "unplaced_accounts": len(report.matches) - report.placed_accounts,
            **report.unplaced,
            "match_rate": f"{report.match_rate:.4f}",
        }
        self.stdout.write(
            "Address-point coverage: "
            + "; ".join(f"{name}={value}" for name, value in counts.items())
        )
