"""Address-point enrichment, for the Brazos properties that BCAD's parcel layer leaves out.

So far it only measures. ``address_points`` reads the county's points, ``address_matching`` has the
rules of the match, and this module chooses the properties and records the operation. It is
separate from Coordinate enrichment, which takes coordinates from an earlier year's parcel layer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Q

from counties.brazos.address_matching import MatchTier, Placement, Unplaced, match_addresses
from counties.brazos.address_points import (
    ADDRESS_POINTS_QUERY,
    ADDRESS_POINTS_URL,
    AddressPointSource,
    read_address_points,
)
from counties.brazos.models import BrazosPropertySnapshot, PropertyAccount, PropertyImprovement
from counties.brazos.stage_reporting import SilentStageReporter, StageReporter
from counties.common.import_audit import audited_operation
from counties.common.models import ImportOperation


class InvalidAddressPointEnrichmentRequest(ValueError):
    """The request cannot be measured, whatever the county's address points hold."""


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
        """The counts that the Import operation stores."""
        return {
            "eligible_accounts": len(self.matches),
            "placed_accounts": self.placed_accounts,
            "placed": self.placed,
            "unplaced_accounts": len(self.matches) - self.placed_accounts,
            "unplaced": self.unplaced,
            "match_rate": self.match_rate,
        }


class BrazosAddressPointEnrichment:
    """Measure which properties the county's address points can place."""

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
            _require_published_year(request.target_year)
            source = self._read_source(operation)
            report = AddressPointEnrichmentReport(
                target_year=request.target_year,
                source=source,
                matches=match_addresses(source.points, _eligible_addresses(request.target_year)),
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


def _require_published_year(year: int) -> None:
    snapshot = BrazosPropertySnapshot.objects.filter(is_active=True).first()
    if snapshot is None:
        raise InvalidAddressPointEnrichmentRequest("No Brazos property snapshot is published.")
    if snapshot.tax_year != year:
        raise InvalidAddressPointEnrichmentRequest(
            f"{year} is not the year of the published Brazos property snapshot, which is "
            f"{snapshot.tax_year}."
        )


def _eligible_addresses(year: int) -> dict[str, str]:
    """The address of each property that owns a residential improvement and has no coordinates.

    Other accounts stay without a position. The address of a business is not the place of a parcel,
    and a mobile home stands on land that belongs to another account.
    """
    residential = PropertyImprovement.objects.filter(
        prop_id=OuterRef("prop_id"), tax_year=year, improvement_type="R"
    )
    return dict(
        PropertyAccount.objects.filter(
            Q(latitude__isnull=True) | Q(longitude__isnull=True),
            Exists(residential),
            tax_year=year,
        )
        .order_by("prop_id")
        .values_list("prop_id", "situs_address")
    )
