"""Address-point enrichment, for the Brazos properties that BCAD's parcel layer leaves out.

``address_points`` reads the county's points, and ``address_matching`` has the rules of the match.
``census_geocoder`` asks the US Census geocoder about the addresses that the points do not place,
unless the request leaves it out, and then no address is sent.
This module chooses the properties, writes their positions and records the operation. A placed
property that the layer gave no living area also gets that of the certified export (#585). It also
measures the match on the homes that have a parcel (``check_accuracy``). It is separate from
Coordinate enrichment, which takes coordinates from an earlier year's parcel layer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from statistics import median

from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery, Sum

from counties.brazos.address_matching import (
    MatchTier,
    Placement,
    SitusAddress,
    Unplaced,
    match_addresses,
    metres_between,
    street_addresses,
)
from counties.brazos.address_points import (
    ADDRESS_POINTS_QUERY,
    ADDRESS_POINTS_URL,
    AddressPointSource,
    read_address_points,
)
from counties.brazos.census_geocoder import (
    CENSUS_BENCHMARK,
    CENSUS_GEOCODER_URL,
    Geocode,
    NotGeocoded,
    geocode,
)
from counties.brazos.column_limits import fits_column, limits_by_column
from counties.brazos.gis_refresh import COORDINATE_FIELDS
from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    AddressPointEnrichmentOutcome,
    BrazosPropertySnapshot,
    CoordinateSource,
    PropertyAccount,
    PropertyImprovement,
    PropertyImprovementDetail,
)
from counties.brazos.readiness import residential_improvements
from counties.brazos.stage_reporting import SilentStageReporter, StageReporter
from counties.common.import_audit import audited_operation
from counties.common.import_writers import fenced_write
from counties.common.models import ImportOperation

#: The answers of the county's points after which the geocoder is asked. When BCAD and the county
#: disagree about the direction it is not: it does not say which side it chose.
ASKED_OF_GEOCODER = frozenset({Unplaced.NO_ADDRESS_POINT, Unplaced.POINTS_APART})
#: The detail rows that add up to the living area of a home, and the types of the improvements whose
#: rows count: residential and mobile home. For about 99% of the homes that have both, the sum is
#: the parcel layer's living area to the square foot (measured 2026-12-30).
LIVING_AREA_ROWS = ("MAIN AREA", "SECOND FLOOR")
LIVING_AREA_IMPROVEMENTS = ("R", "M")


class InvalidAddressPointEnrichmentRequest(ValueError):
    """The request is refused, whatever the two sources hold."""


class AddressPointEnrichmentRejected(Exception):
    """The measurement does not allow the positions to be written."""

    def __init__(self, report: AddressPointEnrichmentReport, reason: str) -> None:
        self.report = report
        super().__init__(reason)


@dataclass(frozen=True)
class AddressPointEnrichmentRequest:
    """What the operator asks for."""

    target_year: int
    actor: str = ""
    origin: str = "operator"
    #: Whether the US Census geocoder is asked, which sends it the address of each home that the
    #: county's points do not place.
    ask_geocoder: bool = True


def _unplaced_counts(matches: Mapping[str, Placement | Unplaced]) -> dict[str, int]:
    """How many properties have no position, and how many of these for each reason."""
    reasons = Counter(match for match in matches.values() if isinstance(match, Unplaced))
    return {
        "unplaced_accounts": reasons.total(),
        **{reason.value: reasons[reason] for reason in Unplaced},
    }


@dataclass(frozen=True)
class AddressPointAccuracyReport:
    """How far the county's points are from the parcels of the homes that have both."""

    target_year: int
    source: AddressPointSource
    #: The answer of the county's points for each compared home, by its ``prop_id``.
    matches: Mapping[str, Placement | Unplaced]
    #: The distance of each placed home's match to its position in the parcel, by the tier.
    metres: Mapping[MatchTier, Sequence[float]]

    @property
    def counts(self) -> dict[str, int]:
        return {
            "compared_accounts": len(self.matches),
            "placed_accounts": sum(map(len, self.metres.values())),
            **_unplaced_counts(self.matches),
        }

    @property
    def tiers(self) -> dict[str, dict[str, float]]:
        """The distances of each tier. One that placed no home has only its count."""
        return {tier.value: _distances(self.metres[tier]) for tier in MatchTier}

    def evidence(self) -> dict[str, object]:
        """What the Import operation stores."""
        return {**self.counts, "tiers": self.tiers}


def _distances(metres: Sequence[float]) -> dict[str, float]:
    if not metres:
        return {"placed_accounts": 0}
    ordered = sorted(metres)
    # The nearest rank: the smallest distance that at least 95% of the homes do not exceed.
    rank = (95 * len(ordered) + 99) // 100
    return {
        "placed_accounts": len(ordered),
        "median_m": round(median(ordered), 1),
        "p95_m": round(ordered[rank - 1], 1),
        "max_m": round(ordered[-1]),
        "over_1_km": sum(distance > 1_000 for distance in ordered),
    }


@dataclass(frozen=True)
class AddressPointEnrichmentReport:
    """What the two sources say about each property that has no coordinates."""

    target_year: int
    source: AddressPointSource
    #: The answer of the county's points for each eligible property, by its ``prop_id``.
    matches: Mapping[str, Placement | Unplaced]
    #: The answer of the geocoder for each property that it was asked about. ``None`` when the
    #: request left the geocoder out.
    geocoded: Mapping[str, Geocode | NotGeocoded] | None
    #: The certified export's living area of each eligible property that has none, by its
    #: ``prop_id``. It is ``None`` where the export has none either.
    export_living_areas: Mapping[str, Decimal | None]

    @property
    def address_point_counts(self) -> dict[str, int]:
        """How many properties each tier placed, and how many have no position, by the reason."""
        tiers = Counter(
            match.tier for match in self.matches.values() if isinstance(match, Placement)
        )
        return {
            "placed_accounts": tiers.total(),
            **{tier.value: tiers[tier] for tier in MatchTier},
            **_unplaced_counts(self.matches),
        }

    @property
    def not_asked_accounts(self) -> int:
        """How many properties a request that leaves the geocoder out did not ask it about."""
        if self.geocoded is not None:
            return 0
        return sum(match in ASKED_OF_GEOCODER for match in self.matches.values())

    @property
    def geocoder_counts(self) -> dict[str, int]:
        """The same for the geocoder, and how many properties share a position.

        Only for a geocoder that was asked.
        """
        assert self.geocoded is not None
        places = [answer for answer in self.geocoded.values() if isinstance(answer, Geocode)]
        exact = sum(place.exact for place in places)
        shared = Counter((place.latitude, place.longitude) for place in places)
        reasons = Counter(
            answer for answer in self.geocoded.values() if isinstance(answer, NotGeocoded)
        )
        return {
            "asked_accounts": len(self.geocoded),
            "placed_accounts": len(places),
            "exact": exact,
            "not_exact": len(places) - exact,
            "unplaced_accounts": reasons.total(),
            **{reason.value: reasons[reason] for reason in NotGeocoded},
            "shared_position_accounts": sum(count for count in shared.values() if count > 1),
        }

    @property
    def placed_accounts(self) -> int:
        """How many properties either source placed."""
        by_points = self.address_point_counts["placed_accounts"]
        if self.geocoded is None:
            return by_points
        return by_points + self.geocoder_counts["placed_accounts"]

    @property
    def match_rate(self) -> float:
        return self.placed_accounts / len(self.matches) if self.matches else 0.0

    @property
    def living_area(self) -> dict[str, int]:
        """How many placed properties have a living area from each source, or none."""
        placed = [prop_id for prop_id in self.matches if self.position(prop_id)]
        without = [key for key in placed if key in self.export_living_areas]
        filled = sum(self.export_living_areas[key] is not None for key in without)
        return {
            "from_export": filled,
            "from_parcel_layer": len(placed) - len(without),
            "unknown": len(without) - filled,
        }

    def evidence(self) -> dict[str, object]:
        """The counts that the Import operation and the audit row store."""
        return {
            "eligible_accounts": len(self.matches),
            "placed_accounts": self.placed_accounts,
            "unplaced_accounts": len(self.matches) - self.placed_accounts,
            "match_rate": self.match_rate,
            "address_points": self.address_point_counts,
            "geocoder": (
                {"asked": False, "not_asked_accounts": self.not_asked_accounts}
                if self.geocoded is None
                else self.geocoder_counts
            ),
            "living_area": self.living_area,
        }

    def position(self, prop_id: str) -> tuple[Placement | Geocode, CoordinateSource, int] | None:
        """The place of a property, the source that gave it and the source's year, if it has one."""
        match = self.matches.get(prop_id)
        if isinstance(match, Placement):
            return match, CoordinateSource.ADDRESS_POINT, self.source.source_year
        answer = (self.geocoded or {}).get(prop_id)
        if isinstance(answer, Geocode):
            # The geocoder publishes no year of its own.
            return answer, CoordinateSource.STREET_GEOCODE, self.target_year
        return None


@dataclass(frozen=True)
class AddressPointEnrichmentResult:
    """What one applied enrichment wrote."""

    report: AddressPointEnrichmentReport
    audit_id: int
    updated_count: int


class BrazosAddressPointEnrichment:
    """Measure which properties the two sources can place, place them, and check the points."""

    def __init__(self, reporter: StageReporter | None = None):
        self._reporter = reporter or SilentStageReporter()

    def analyze(self, request: AddressPointEnrichmentRequest) -> AddressPointEnrichmentReport:
        """Measure the match without changing a property."""
        with audited_operation(
            "brazos",
            "address_point_analysis",
            actor=request.actor,
            origin=request.origin,
            requested_year=request.target_year,
        ) as operation:
            return self._measure(request, operation)

    def apply(
        self, request: AddressPointEnrichmentRequest, *, minimum_match_rate: float
    ) -> AddressPointEnrichmentResult:
        """Measure the match, and place the properties when at least that share can be placed."""
        if not 0 <= minimum_match_rate <= 1:  # Also refuses "nan".
            raise InvalidAddressPointEnrichmentRequest(
                "The minimum match rate must be a number between 0 and 1."
            )
        with audited_operation(
            "brazos",
            "address_point_enrichment",
            actor=request.actor,
            origin=request.origin,
            requested_year=request.target_year,
            evidence={"minimum_match_rate": minimum_match_rate},
        ) as operation:
            _require_parcel_layer(request.target_year)
            report = self._measure(request, operation)
            if reason := _rejection(report, minimum_match_rate):
                raise AddressPointEnrichmentRejected(report, reason)
            audit = _place(report, minimum_match_rate)
            operation.publication_before = operation.publication_after = {
                "snapshot_id": audit.snapshot_id,
                "tax_year": report.target_year,
            }
            operation.evidence.update(
                address_point_audit_id=audit.pk, updated_count=audit.updated_count
            )
            return AddressPointEnrichmentResult(report, audit.pk, audit.updated_count)

    def check_accuracy(self, request: AddressPointEnrichmentRequest) -> AddressPointAccuracyReport:
        """Match the homes that have a parcel, and measure how far each match is from it."""
        with audited_operation(
            "brazos",
            "address_point_accuracy",
            actor=request.actor,
            origin=request.origin,
            requested_year=request.target_year,
        ) as operation:
            _published_snapshot(BrazosPropertySnapshot.objects.all(), request.target_year)
            addresses, positions = {}, {}
            for prop_id, street, city, postal_code, latitude, longitude in _homes_with_a_parcel(
                request.target_year
            ).values_list(
                "prop_id", "situs_address", "situs_city", "situs_zip", "latitude", "longitude"
            ):
                addresses[prop_id] = SitusAddress(street, city, postal_code)
                positions[prop_id] = (float(latitude), float(longitude))
            if not addresses:
                raise InvalidAddressPointEnrichmentRequest(
                    f"No home of {request.target_year} has a position from BCAD's parcel layer, so "
                    "there is nothing to compare."
                )
            source = self._read_source(operation)
            matches = match_addresses(source.points, addresses)
            metres: dict[MatchTier, list[float]] = {tier: [] for tier in MatchTier}
            for prop_id, match in matches.items():
                if isinstance(match, Placement):
                    metres[match.tier].append(
                        metres_between((match.latitude, match.longitude), positions[prop_id])
                    )
            report = AddressPointAccuracyReport(request.target_year, source, matches, metres)
            operation.evidence["accuracy"] = report.evidence()
            return report

    def _measure(
        self, request: AddressPointEnrichmentRequest, operation: ImportOperation
    ) -> AddressPointEnrichmentReport:
        """Ask both sources, and record the counts, without changing a property."""
        _published_snapshot(BrazosPropertySnapshot.objects.all(), request.target_year)
        source = self._read_source(operation)
        addresses = {
            prop_id: SitusAddress(street, city, postal_code)
            for prop_id, street, city, postal_code in _eligible_accounts(
                request.target_year
            ).values_list("prop_id", "situs_address", "situs_city", "situs_zip")
        }
        matches = match_addresses(source.points, addresses)
        left = {
            prop_id: address
            for prop_id, address in addresses.items()
            if matches[prop_id] in ASKED_OF_GEOCODER
        }
        report = AddressPointEnrichmentReport(
            target_year=request.target_year,
            source=source,
            matches=matches,
            geocoded=(
                self._geocode(left, source, operation)
                if request.ask_geocoder
                else self._leave_geocoder_out(operation)
            ),
            export_living_areas=export_living_areas(request.target_year),
        )
        operation.evidence["measured"] = report.evidence()
        if reason := _living_area_that_does_not_fit(report):
            raise AddressPointEnrichmentRejected(report, reason)
        return report

    def _read_source(self, operation: ImportOperation) -> AddressPointSource:
        """Read the points, recording what is asked before the service can fail."""
        operation.evidence.update(service=ADDRESS_POINTS_URL, query=ADDRESS_POINTS_QUERY)
        source = read_address_points(log=self._reporter.stdout.write)
        operation.evidence.update(
            points_read=source.points_read,
            points_without_position=source.points_without_position,
            points_sha256=source.sha256,
            source_year=source.source_year,
        )
        return source

    @staticmethod
    def _leave_geocoder_out(operation: ImportOperation) -> None:
        operation.evidence["geocoder"] = {"asked": False}

    def _geocode(
        self,
        addresses: Mapping[str, SitusAddress],
        source: AddressPointSource,
        operation: ImportOperation,
    ) -> dict[str, Geocode | NotGeocoded]:
        """Ask the geocoder, recording what is asked before the service can fail."""
        operation.evidence["geocoder"] = {
            "service": CENSUS_GEOCODER_URL,
            "benchmark": CENSUS_BENCHMARK,
        }
        streets = street_addresses(
            source.points, {prop_id: address.street for prop_id, address in addresses.items()}
        )
        return geocode(
            {
                prop_id: replace(address, street=streets[prop_id])
                for prop_id, address in addresses.items()
            },
            log=self._reporter.stdout.write,
        )


def _living_area_that_does_not_fit(report: AddressPointEnrichmentReport) -> str | None:
    """Which living area of ``report`` cannot be stored, if any that would be written cannot."""
    limits = limits_by_column(PropertyAccount)["living_area"]
    for prop_id, area in report.export_living_areas.items():
        if report.position(prop_id) and not fits_column(area, limits):
            return (
                f"The certified export gives property {prop_id} a living area of {area} square "
                "feet, which is too large to be stored."
            )
    return None


def _rejection(report: AddressPointEnrichmentReport, minimum_match_rate: float) -> str | None:
    """Why the positions of ``report`` must not be written, if anything says so."""
    if not report.matches:
        return "No property that owns a residential improvement is without coordinates."
    if not report.placed_accounts and report.geocoded is None:
        return (
            "The county's address points place no property, and the US Census geocoder was not "
            "asked."
        )
    if not report.placed_accounts:
        return "Neither the county's address points nor the US Census geocoder places a property."
    if report.match_rate < minimum_match_rate:
        return (
            f"The measured match rate of {report.match_rate:.4f} is below the required minimum "
            f"of {minimum_match_rate}."
        )
    return None


def _place(
    report: AddressPointEnrichmentReport, minimum_match_rate: float
) -> AddressPointEnrichmentAudit:
    """Write the measured positions and the audit row, or neither."""
    with fenced_write():
        # Asking the two services takes minutes, so the snapshot is checked again under its lock.
        snapshot = _published_snapshot(
            BrazosPropertySnapshot.objects.select_for_update(), report.target_year
        )
        placed = []
        # Only accounts that are still eligible: a position that exists is never replaced.
        for account in _eligible_accounts(report.target_year).select_for_update():
            if position := report.position(account.prop_id):
                place, account.coordinate_source, account.coordinate_source_year = position
                account.latitude = Decimal(str(place.latitude))
                account.longitude = Decimal(str(place.longitude))
                if account.living_area is None:
                    account.living_area = report.export_living_areas.get(account.prop_id)
                placed.append(account)
        # Small batches: the time of one statement grows with the square of its rows.
        PropertyAccount.objects.bulk_update(
            placed, [*COORDINATE_FIELDS, "living_area"], batch_size=200
        )
        return AddressPointEnrichmentAudit.objects.create(
            snapshot=snapshot,
            target_year=report.target_year,
            outcome=AddressPointEnrichmentOutcome.APPLIED,
            minimum_match_rate=Decimal(str(minimum_match_rate)),
            evidence={"source_year": report.source.source_year, **report.evidence()},
            updated_count=len(placed),
        )


def _published_snapshot(
    snapshots: QuerySet[BrazosPropertySnapshot], year: int
) -> BrazosPropertySnapshot:
    """The published one of ``snapshots``, or raise when it is not of ``year``."""
    snapshot = snapshots.filter(is_active=True).first()
    if snapshot is None:
        raise InvalidAddressPointEnrichmentRequest("No Brazos property snapshot is published.")
    if snapshot.tax_year != year:
        raise InvalidAddressPointEnrichmentRequest(
            f"{year} is not the year of the published Brazos property snapshot, which is "
            f"{snapshot.tax_year}."
        )
    return snapshot


def _require_parcel_layer(year: int) -> None:
    """Raise when the parcel layer placed no property of the published ``year``.

    Every home would then be eligible, also the tens of thousands that have a parcel.
    """
    _published_snapshot(BrazosPropertySnapshot.objects.all(), year)
    if not PropertyAccount.objects.filter(
        tax_year=year, coordinate_source=CoordinateSource.PARCEL_LAYER
    ).exists():
        raise InvalidAddressPointEnrichmentRequest(
            f"BCAD's parcel layer is not loaded for {year}, so --apply would also place the homes "
            'that have a parcel. Load the layer first: see "A lost file of a Brazos import" '
            "in docs/guides/DATABASE.md."
        )


def _eligible_accounts(year: int) -> QuerySet[PropertyAccount]:
    """The properties that own a residential improvement and have no coordinates.

    Other accounts stay without a position. The address of a business is not the place of a parcel,
    and a mobile home stands on land that belongs to another account.
    """
    return PropertyAccount.objects.filter(
        Q(latitude__isnull=True) | Q(longitude__isnull=True),
        Exists(residential_improvements(year)),
        tax_year=year,
    ).order_by("prop_id")


def _homes_with_a_parcel(year: int) -> QuerySet[PropertyAccount]:
    """The properties that own a residential improvement and have a position from the layer."""
    return PropertyAccount.objects.filter(
        Exists(residential_improvements(year)),
        tax_year=year,
        coordinate_source=CoordinateSource.PARCEL_LAYER,
        latitude__isnull=False,
        longitude__isnull=False,
    ).order_by("prop_id")


def export_living_areas(year: int) -> dict[str, Decimal | None]:
    """The certified export's living area of each eligible property that has none.

    It is the area of all its residential buildings and mobile homes. A total that is not above zero
    says nothing about the home.
    """
    homes = PropertyImprovement.objects.filter(
        prop_id=OuterRef(OuterRef("prop_id")),
        tax_year=year,
        improvement_type__in=LIVING_AREA_IMPROVEMENTS,
    )
    area = (
        PropertyImprovementDetail.objects.filter(
            prop_id=OuterRef("prop_id"),
            imp_id__in=homes.values("imp_id"),
            tax_year=year,
            detail_description__in=LIVING_AREA_ROWS,
        )
        .values("prop_id")
        .annotate(area=Sum("detail_quantity"))
        .values("area")
    )
    areas = (
        _eligible_accounts(year)
        .filter(living_area__isnull=True)
        .annotate(_export_area=Subquery(area))
        .values_list("prop_id", "_export_area")
    )
    return {prop_id: total if total and total > 0 else None for prop_id, total in areas}
