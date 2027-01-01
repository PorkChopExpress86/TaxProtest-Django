"""CLI adapter for Address-point enrichment, and for the check of its accuracy."""

from collections.abc import Mapping

from django.core.management.base import BaseCommand, CommandError

from counties.brazos.address_point_enrichment import (
    AddressPointAccuracyReport,
    AddressPointEnrichmentRejected,
    AddressPointEnrichmentReport,
    AddressPointEnrichmentRequest,
    BrazosAddressPointEnrichment,
    InvalidAddressPointEnrichmentRequest,
)
from counties.brazos.address_points import AddressPointSourceError
from counties.brazos.census_geocoder import CensusGeocoderError


class Command(BaseCommand):
    help = (
        "Measure how many of the Brazos properties without coordinates that own a residential "
        "improvement the county's 911 address points can place, and how many of the others the US "
        "Census geocoder can place. With --apply, place them, "
        "and give those without a living area the one in the certified export. "
        "A later import with parcel data keeps the position of a home whose address is unchanged. "
        "One without parcel data, such as load_brazos_cad, loses them all. Once an import is "
        "published, run this command again, first without --apply, to place the homes that have no "
        "position. Do not use --apply while a Brazos candidate waits to be approved or applied. "
        "--apply is refused before the parcel layer is loaded. With --check-accuracy, measure "
        "instead how far the address points are from BCAD's parcels, for the homes that have both."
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
        parser.add_argument(
            "--check-accuracy",
            action="store_true",
            help="Match the homes that have a parcel, and print how far the matches are from it. "
            "This changes no property and does not ask the geocoder.",
        )

        parser.add_argument(
            "--skip-geocoder",
            action="store_true",
            help="Do not ask the US Census geocoder, so that no address is sent to it. The homes "
            "that the address points do not place then stay without a position.",
        )

    def handle(self, *args, **options):
        request = AddressPointEnrichmentRequest(
            target_year=options["year"],
            actor=options["actor"],
            origin="command",
            ask_geocoder=not options["skip_geocoder"],
        )
        enrichment = BrazosAddressPointEnrichment(reporter=self)
        minimum = options["minimum_match_rate"]
        if options["check_accuracy"] and (options["apply"] or minimum is not None):
            raise CommandError(
                "--check-accuracy cannot be combined with --apply or --minimum-match-rate."
            )
        if options["apply"] and minimum is None:
            raise CommandError("--apply requires an explicit --minimum-match-rate.")
        try:
            if options["check_accuracy"]:
                self._write_accuracy(enrichment.check_accuracy(request))
                self.stdout.write(self.style.WARNING("Analysis complete; no property was changed."))
                return
            if not options["apply"]:
                self._write_report(enrichment.analyze(request))
                self.stdout.write(self.style.WARNING("Analysis complete; no property was changed."))
                return
            result = enrichment.apply(request, minimum_match_rate=minimum)
        except AddressPointEnrichmentRejected as exc:
            self._write_report(exc.report)
            raise CommandError(f"{exc} No property was changed.") from exc
        except (
            AddressPointSourceError,
            CensusGeocoderError,
            InvalidAddressPointEnrichmentRequest,
        ) as exc:
            raise CommandError(str(exc)) from exc
        self._write_report(result.report)
        count = result.updated_count
        properties = "1 property" if count == 1 else f"{count} properties"
        self.stdout.write(
            self.style.SUCCESS(
                f"Address-point enrichment applied: {properties} placed. "
                f"Audit row: {result.audit_id}."
            )
        )

    def _write_report(self, report: AddressPointEnrichmentReport) -> None:
        self._write_counts(
            "Address-point coverage",
            {
                "source_year": report.source.source_year,
                "target_year": report.target_year,
                "points_read": report.source.points_read,
                "points_without_position": report.source.points_without_position,
                "eligible_accounts": len(report.matches),
                **report.address_point_counts,
            },
        )
        self._write_geocoder(report)
        self._write_counts(
            "Total coverage",
            {
                "placed_accounts": report.placed_accounts,
                "unplaced_accounts": len(report.matches) - report.placed_accounts,
                "match_rate": f"{report.match_rate:.4f}",
                **{f"living_area_{source}": count for source, count in report.living_area.items()},
            },
        )

    def _write_geocoder(self, report: AddressPointEnrichmentReport) -> None:
        if report.geocoded is None:
            self.stdout.write(
                "Geocoder coverage: the US Census geocoder was not asked; "
                f"not_asked_accounts={report.not_asked_accounts}"
            )
            return
        geocoder = report.geocoder_counts
        self._write_counts("Geocoder coverage", geocoder)
        if geocoder["placed_accounts"]:
            self.stdout.write(
                "The US Census geocoder works out a position along the street from the house "
                "number, and ignores the unit. So the units of one building share a position: "
                f"{geocoder['shared_position_accounts']} of the {geocoder['placed_accounts']} "
                "properties that it can place have the same position as another one."
            )

    def _write_accuracy(self, report: AddressPointAccuracyReport) -> None:
        self._write_counts(
            "Accuracy",
            {
                "source_year": report.source.source_year,
                "target_year": report.target_year,
                **report.counts,
            },
        )
        for tier, distances in report.tiers.items():
            self._write_counts(f"Accuracy of {tier}", distances)

    def _write_counts(self, name: str, counts: Mapping[str, object]) -> None:
        self.stdout.write(
            f"{name}: " + "; ".join(f"{count}={value}" for count, value in counts.items())
        )
