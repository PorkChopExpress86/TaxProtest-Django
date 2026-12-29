"""CLI adapter for Address-point enrichment."""

from django.core.management.base import BaseCommand, CommandError

from counties.brazos.address_point_enrichment import (
    AddressPointEnrichmentRejected,
    AddressPointEnrichmentReport,
    AddressPointEnrichmentRequest,
    BrazosAddressPointEnrichment,
    InvalidAddressPointEnrichmentRequest,
)
from counties.brazos.address_points import AddressPointSourceError


class Command(BaseCommand):
    help = (
        "Measure how many of the Brazos properties without coordinates that own a residential "
        "improvement the county's 911 address points can place. With --apply, place them, and "
        "give those without a living area the one in the certified export. "
        "Apply it again after refresh_brazos_annual or load_brazos_cad: these recreate the "
        "properties without what it gave them."
    )

    def add_arguments(self, parser):
        parser.add_argument("--actor", default="")
        parser.add_argument(
            "--year", type=int, required=True, help="Tax year of the published property snapshot."
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Place the properties, if the measured share is at least --minimum-match-rate.",
        )
        parser.add_argument(
            "--minimum-match-rate",
            type=float,
            help="The share of the eligible properties that must be placed (0 to 1). Required with "
            "--apply.",
        )

    def handle(self, *args, **options):
        request = AddressPointEnrichmentRequest(
            target_year=options["year"], actor=options["actor"], origin="command"
        )
        enrichment = BrazosAddressPointEnrichment(reporter=self)
        minimum = options["minimum_match_rate"]
        if options["apply"] and minimum is None:
            raise CommandError("--apply requires an explicit --minimum-match-rate.")
        try:
            if not options["apply"]:
                self._write_report(enrichment.analyze(request))
                self.stdout.write(self.style.WARNING("Analysis complete; no property was changed."))
                return
            result = enrichment.apply(request, minimum_match_rate=minimum)
        except AddressPointEnrichmentRejected as exc:
            self._write_report(exc.report)
            raise CommandError(f"{exc} No property was changed.") from exc
        except (AddressPointSourceError, InvalidAddressPointEnrichmentRequest) as exc:
            raise CommandError(str(exc)) from exc
        self._write_report(result.report)
        count = result.updated_count
        properties = "1 property" if count == 1 else f"{count} properties"
        self.stdout.write(
            self.style.SUCCESS(
                f"Address-point enrichment applied: {properties} placed from the county's address "
                f"points of {result.report.source.source_year}. Audit row: {result.audit_id}."
            )
        )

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
            **{f"living_area_{source}": count for source, count in report.living_area.items()},
        }
        self.stdout.write(
            "Address-point coverage: "
            + "; ".join(f"{name}={value}" for name, value in counts.items())
        )
