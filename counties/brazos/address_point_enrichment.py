"""Address-point enrichment, for the Brazos properties that BCAD's parcel layer leaves out.

``address_points`` reads the county's points, ``address_matching`` has the rules of the match, and
this module chooses the properties, writes their positions and records the operation. It is separate
from Coordinate enrichment, which takes coordinates from an earlier year's parcel layer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q, QuerySet

from counties.brazos.address_matching import MatchTier, Placement, Unplaced, match_addresses
from counties.brazos.address_points import (
    ADDRESS_POINTS_QUERY,
    ADDRESS_POINTS_URL,
    AddressPointSource,
    read_address_points,
)
from counties.brazos.gis_refresh import COORDINATE_FIELDS
from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    AddressPointEnrichmentOutcome,
    BrazosPropertySnapshot,
    CoordinateSource,
    PropertyAccount,
    PropertyImprovement,
)
from counties.brazos.stage_reporting import SilentStageReporter, StageReporter
from counties.common.import_audit import audited_operation
from counties.common.import_writers import fenced_write
from counties.common.models import ImportOperation


class InvalidAddressPointEnrichmentRequest(ValueError):
    """The request is refused, whatever the county's address points hold."""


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


@dataclass(frozen=True)
class AddressPointEnrichmentReport:
    """What the county's address points say about each property that has no coordinates."""

    target_year: int
    source: AddressPointSource
    #: The answer for each eligible property, by its ``prop_id``.
    matches: Mapping[str, Placement | Unplaced]

    @property
    def placed(self) -> dict[MatchTier, int]:
        """How many properties each tier placed."""
        tiers = Counter(
            match.tier for match in self.matches.values() if isinstance(match, Placement)
        )
        return {tier: tiers[tier] for tier in MatchTier}

    @property
    def unplaced(self) -> dict[Unplaced, int]:
        """How many properties have no position, by the reason."""
        reasons = Counter(match for match in self.matches.values() if isinstance(match, Unplaced))
        return {reason: reasons[reason] for reason in Unplaced}

    @property
    def placed_accounts(self) -> int:
        return sum(self.placed.values())

    @property
    def match_rate(self) -> float:
        return self.placed_accounts / len(self.matches) if self.matches else 0.0

    def evidence(self) -> dict[str, object]:
        """The counts that the Import operation and the audit row store."""
        return {
            "eligible_accounts": len(self.matches),
            "placed_accounts": self.placed_accounts,
            "placed": self.placed,
            "unplaced_accounts": len(self.matches) - self.placed_accounts,
            "unplaced": self.unplaced,
            "match_rate": self.match_rate,
        }


@dataclass(frozen=True)
class AddressPointEnrichmentResult:
    """What one applied enrichment wrote."""

    report: AddressPointEnrichmentReport
    audit_id: int
    updated_count: int


class BrazosAddressPointEnrichment:
    """Measure which properties the county's address points can place, and place them."""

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

    def _measure(
        self, request: AddressPointEnrichmentRequest, operation: ImportOperation
    ) -> AddressPointEnrichmentReport:
        """Match every eligible property, and record the counts, without changing a property."""
        _published_snapshot(BrazosPropertySnapshot.objects.all(), request.target_year)
        source = self._read_source(operation)
        addresses = dict(
            _eligible_accounts(request.target_year).values_list("prop_id", "situs_address")
        )
        report = AddressPointEnrichmentReport(
            target_year=request.target_year,
            source=source,
            matches=match_addresses(source.points, addresses),
        )
        operation.evidence["measured"] = report.evidence()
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


def _rejection(report: AddressPointEnrichmentReport, minimum_match_rate: float) -> str | None:
    """Why the positions of ``report`` must not be written, if anything says so."""
    if not report.matches:
        return "No property that owns a residential improvement is without coordinates."
    if not report.placed_accounts:
        return "The county's address points place no property."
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
        # Reading the points takes minutes, so the snapshot is checked again under its lock.
        snapshot = _published_snapshot(
            BrazosPropertySnapshot.objects.select_for_update(), report.target_year
        )
        placed = []
        # Only accounts that are still eligible: a position that exists is never replaced.
        for account in _eligible_accounts(report.target_year).select_for_update():
            match = report.matches.get(account.prop_id)
            if isinstance(match, Placement):
                account.latitude = Decimal(str(match.latitude))
                account.longitude = Decimal(str(match.longitude))
                account.coordinate_source = CoordinateSource.ADDRESS_POINT
                account.coordinate_source_year = report.source.source_year
                placed.append(account)
        # Small batches: see GisRefreshStage._load.
        PropertyAccount.objects.bulk_update(placed, COORDINATE_FIELDS, batch_size=200)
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


def _eligible_accounts(year: int) -> QuerySet[PropertyAccount]:
    """The properties that own a residential improvement and have no coordinates.

    Other accounts stay without a position. The address of a business is not the place of a parcel,
    and a mobile home stands on land that belongs to another account.
    """
    residential = PropertyImprovement.objects.filter(
        prop_id=OuterRef("prop_id"), tax_year=year, improvement_type="R"
    )
    return PropertyAccount.objects.filter(
        Q(latitude__isnull=True) | Q(longitude__isnull=True),
        Exists(residential),
        tax_year=year,
    ).order_by("prop_id")
