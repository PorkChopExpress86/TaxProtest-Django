"""Brazos County (BCAD) bound to the shared county web layer.

BCAD's PACS export is shaped nothing like HCAD's — ``PropertyAccount`` joins to
``PropertyLand`` / ``PropertyImprovement`` on a plain ``prop_id`` string, living
area comes off the account rather than a building row, and quality is a class
code rather than a letter grade. This adapter absorbs all of that so the shared
views and templates see the same neutral records they see for Harris.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from django.db.models import Sum
from django.urls import reverse

from counties.brazos.models import (
    BrazosPropertySnapshot,
    PropertyAccount,
    PropertyExtraFeature,
    PropertyLand,
)
from counties.brazos.readiness import (
    VALUE_BASIS,
    BrazosActiveSnapshotReadiness,
    BrazosReadinessProjection,
)
from counties.brazos.similarity import (
    find_similar_properties,
    load_amenities,
    primary_improvement,
)
from counties.brazos.tax_units import NON_LEVYING_UNITS
from counties.common.contracts import (
    Column,
    Comp,
    CountyAdapter,
    CountyProfile,
    DetailRow,
    PropertyCapabilities,
    ScoreComponent,
    SearchField,
    Subject,
)
from counties.common.similarity_math import get_similarity_label
from counties.common.tax_impact import calculate_tax_impact, unavailable_tax_impact

COUNTY_SLUG = "brazos"

SORT_MAP = {
    "prop_id": "prop_id",
    "owner_name": "owner_name",
    "situs_city": "situs_city",
    "situs_zip": "situs_zip",
}

BRAZOS_PROFILE = CountyProfile(
    slug=COUNTY_SLUG,
    display_name="Brazos County",
    district_abbr="BCAD",
    district_name="Brazos Central Appraisal District",
    key_label="Property ID",
    url_prefix="brazos/",
    url_name_prefix="brazos_",
    search_blurb=(
        "Search Brazos Central Appraisal District (BCAD) property records by owner or address."
    ),
    search_notice=(
        "Partial data: Brazos County coverage is smaller than Harris County's. Values and bedroom "
        "and bathroom counts come from BCAD's certified export, which has those counts for roughly "
        "half of residential improvements. City and ZIP come from the certified export too, and so "
        "does the street address where the export has one. Living area and class code come from "
        "BCAD's GIS parcel data, which doesn't cover every property. For a home that it leaves out "
        "but that has a location, living area comes from the certified export, if the export has "
        "it. Location comes from BCAD's "
        "parcel data where it has the property. For a home that it leaves out, location comes "
        "from the county's 911 address points or else from the US Census geocoder, if either can "
        "place its address. Mineral and personal property accounts are not listed. "
        "Comparable and report links are only shown for properties with the location data a "
        "comps analysis needs."
    ),
    search_fields=(
        SearchField("owner_name", "Owner Name", placeholder="Smith"),
        SearchField("address", "Address", placeholder="123 Main St"),
        SearchField("zip_code", "Zip Code", placeholder="77801", maxlength=10),
    ),
    search_columns=(
        Column("Prop ID", "prop_id", format="mono", sort_key="prop_id"),
        Column("Owner", "owner_name", sort_key="owner_name", truncate=True),
        Column("Address", "address", truncate=True),
        Column("City", "city", sort_key="situs_city"),
        Column("Zip", "zip_code", sort_key="situs_zip"),
        Column("Land Value", "land_value", align="right", format="currency"),
        Column("Acreage", "acreage", align="right", format="acres"),
    ),
    comp_columns=(
        Column("Sqft", "living_area", align="right", format="sqft"),
        Column("Bed/Bath", "bedrooms", align="right", format="bedbath"),
        Column("Class", "quality_code", align="center"),
        Column("Assessed Value", "assessed_value", align="right", format="currency"),
    ),
    value_basis=VALUE_BASIS,
    export_text_filters=("owner_name", "address"),
    export_zip_filter="zip_code",
    history_value_note="after any cap",
)


def _format_feature_list(
    features: Sequence[PropertyExtraFeature],
    amenities: frozenset[str],
    max_features: int = 10,
) -> str:
    """Brazos analog of Harris's ``format_feature_list``.

    BCAD stores feature_type/feature_value pairs with no separate description
    field, so the label is built from the pair rather than looked up.
    """
    counts: dict[str, int] = {}
    types: dict[str, str] = {}
    for feature in features:
        label = feature.feature_type or "Unknown"
        if feature.feature_value:
            label = f"{label} ({feature.feature_value})"
        counts[label] = counts.get(label, 0) + 1
        types[label] = feature.feature_type

    # The limit is for the feature rows: an amenity counts in the score, so it is always named.
    kinds = sorted(counts.items())
    shown = kinds[:max_features]
    # A carport can be in both sources. When its feature row is shown, that one names it.
    added = amenities - {types[label] for label, _ in shown}
    # When its feature row is past the limit, the amenity names it, so the row is not left out.
    omitted = sum(types[label] not in added for label, _ in kinds[max_features:])
    shown += [(amenity, 1) for amenity in added]

    items = [f"{label} x{count}" if count > 1 else label for label, count in sorted(shown)]
    if omitted:
        items.append(f"+{omitted} more")
    return ", ".join(items) if items else "None"


def _certified_value_rows(account: PropertyAccount) -> list[DetailRow]:
    """Market value, then each cap that held this tax year's value down, in dollars.

    Market value is before the agricultural deduction and assessed value is after it, so on
    agricultural land the cap amounts do not account for the whole difference.
    """
    rows = []
    if account.total_value is not None:
        rows.append(DetailRow("Market Value", account.total_value, format="currency"))
    for label, amount in (
        ("Homestead Cap Reduction", account.homestead_cap_amount),
        ("Circuit Breaker Cap Reduction", account.circuit_breaker_cap_amount),
    ):
        if amount is not None and amount > 0:
            rows.append(DetailRow(label, amount, format="currency"))
    return rows


class BrazosAdapter(CountyAdapter):
    profile = BRAZOS_PROFILE

    def __init__(self):
        self._readiness = BrazosActiveSnapshotReadiness()

    # -- search ------------------------------------------------------------

    def active_year(self) -> int | None:
        snapshot = self._readiness.active_snapshot()
        return snapshot.tax_year if snapshot else None

    def search_queryset(self, params: Mapping[str, str]):
        qs = self._readiness.search_queryset()
        if params.get("owner_name"):
            qs = qs.filter(owner_name__icontains=params["owner_name"])
        if params.get("address"):
            qs = qs.filter(situs_address__icontains=params["address"])
        if params.get("zip_code"):
            qs = qs.filter(situs_zip__icontains=params["zip_code"])

        primary = SORT_MAP.get(params.get("sort", ""), "owner_name")
        prefix = "-" if params.get("dir") == "desc" else ""
        return qs.order_by(f"{prefix}{primary}", "prop_id")

    def search_context(self, params: Mapping[str, str]) -> dict[str, Any]:
        snapshot = self._readiness.active_snapshot()
        return {
            "active_year": snapshot.tax_year if snapshot else None,
            "dataset_notice": (
                f"Brazos property source year: {snapshot.tax_year}; {snapshot.outcome}. CAD "
                f"source: {snapshot.cad_source_year}; GIS source: "
                f"{snapshot.gis_source_year or 'Unavailable'}."
                if snapshot
                else "No active Brazos property snapshot is available."
            ),
        }

    def search_rows(self, records: Sequence[PropertyAccount]) -> list[dict[str, Any]]:
        if not records:
            return []

        # No FK from PropertyAccount to PropertyLand (both key on a plain
        # prop_id string), so land totals are merged in manually.
        year = records[0].tax_year
        land_by_prop = {
            row["prop_id"]: row
            for row in PropertyLand.objects.filter(
                prop_id__in=[record.prop_id for record in records], tax_year=year
            )
            .values("prop_id")
            .annotate(total_land_value=Sum("land_value"), total_acreage=Sum("acreage"))
        }

        # One bulk comparable-only reading for the page; no comparables search.
        comparable_ready = {
            projection.prop_id
            for projection in self._readiness.static_projections(records)
            if projection.comparable_ready
        }

        rows = []
        for account in records:
            land = land_by_prop.get(account.prop_id, {})
            has_location = account.prop_id in comparable_ready
            rows.append(
                {
                    "prop_id": account.prop_id,
                    "owner_name": account.owner_name,
                    "address": account.situs_address,
                    "city": account.situs_city,
                    "zip_code": account.situs_zip,
                    "land_value": land.get("total_land_value"),
                    "acreage": land.get("total_acreage"),
                    "similar_url": (
                        reverse("brazos_similar_properties", args=[account.prop_id])
                        if has_location
                        else None
                    ),
                    "protest_url": (
                        reverse("brazos_protest_analysis", args=[account.prop_id])
                        if has_location
                        else None
                    ),
                }
            )
        return rows

    # -- subject and comparables -------------------------------------------

    def _comparable_reading(
        self, key: str
    ) -> tuple[BrazosPropertySnapshot, BrazosReadinessProjection] | None:
        """The active snapshot and the subject's comparable-only reading."""
        snapshot = self._readiness.active_snapshot()
        if snapshot is None:
            return None
        account = self._readiness.account(key, snapshot=snapshot)
        if account is None:
            return None
        (reading,) = self._readiness.static_projections([account], snapshot=snapshot)
        return snapshot, reading

    def get_subject(self, key: str) -> Subject | None:
        account = self._readiness.account(key)
        if account is None:
            return None

        year = account.tax_year
        improvement, building = primary_improvement(key, year)
        year_built = (
            improvement.year_built if improvement and improvement.year_built else account.year_built
        )
        features = list(PropertyExtraFeature.objects.filter(prop_id=key, tax_year=year))
        amenities = load_amenities([key], year).get(key, frozenset())

        detail_rows = []
        if account.class_code:
            detail_rows.append(DetailRow("Class Code", account.class_code))
        detail_rows.extend(_certified_value_rows(account))

        locality = ", ".join(part for part in [account.situs_city, "TX"] if part)
        if account.situs_zip:
            locality = f"{locality} {account.situs_zip}".strip()

        return Subject(
            key=account.prop_id,
            address_line=account.situs_address or "Address not on file",
            locality_line=locality,
            owner_name=account.owner_name,
            zip_code=account.situs_zip,
            assessed_value=account.assessed_value,
            living_area=float(account.living_area) if account.living_area else None,
            bedrooms=building.bedrooms if building else None,
            bathrooms=building.bathrooms if building else None,
            year_built=year_built,
            features=_format_feature_list(features, amenities),
            tax_year=year,
            taxed_value=account.assessed_value,
            detail_rows=detail_rows,
        )

    def find_comps(
        self, key: str, *, max_distance_miles: float, max_results: int, min_score: float
    ) -> list[Comp]:
        subject = self._comparable_reading(key)
        if subject is None or not subject[1].comparable_ready:
            return []
        snapshot, reading = subject
        found = find_similar_properties(
            key,
            tax_year=snapshot.tax_year,
            max_distance_miles=max_distance_miles,
            max_results=None,
            min_score=min_score,
        )
        # Filter, then truncate: a home that cannot be compared takes no other home's place.
        peers = self._readiness.static_projections(
            [result["property"] for result in found], snapshot=snapshot
        )
        eligible = [
            result
            for result, peer in zip(found, peers, strict=True)
            if peer.comparable_ready and peer.comparison_mode == reading.comparison_mode
        ]

        comps = []
        for result in eligible[:max_results]:
            account = result["property"]
            building = result["building"]
            comps.append(
                Comp(
                    key=account.prop_id,
                    address=account.situs_address or account.prop_id,
                    zip_code=account.situs_zip,
                    owner_name=account.owner_name,
                    assessed_value=account.assessed_value,
                    living_area=float(account.living_area) if account.living_area else None,
                    bedrooms=building.bedrooms if building else None,
                    bathrooms=building.bathrooms if building else None,
                    # BCAD's class code plays the role Harris's quality grade does.
                    quality_code=account.class_code,
                    features=_format_feature_list(result["features"], result["amenities"]),
                    distance=result["distance"],
                    similarity_score=result["similarity_score"],
                    match_label=get_similarity_label(result["similarity_score"]),
                    score_breakdown=[
                        ScoreComponent.from_mapping(component)
                        for component in result.get("score_breakdown", [])
                    ],
                )
            )
        return comps

    # -- enrichment ---------------------------------------------------------

    def assessment_history(self, key: str, limit: int = 5) -> list[dict[str, Any]]:
        return self._readiness.history_view(key)[:limit]

    def tax_impact(
        self,
        subject: Subject,
        capabilities: PropertyCapabilities,
        median_assessed_value: Decimal | None,
    ):
        if not capabilities.tax_impact_ready:
            return unavailable_tax_impact(
                subject.tax_year, capabilities.reason_for("tax") or "Tax impact is unavailable."
            )
        return calculate_tax_impact(
            account_number=subject.key,
            tax_year=subject.tax_year,
            median_assessed_value=median_assessed_value,
            county=COUNTY_SLUG,
            non_levying=NON_LEVYING_UNITS,
            value_basis=self.profile.value_basis,
        )

    def capabilities(self, key: str) -> PropertyCapabilities:
        readiness = self._readiness.project(key)
        if readiness is None:
            reason = "No active detailed Brazos property record is available for this property."
            return PropertyCapabilities(
                search_ready=False,
                comparable_ready=False,
                report_ready=False,
                tax_impact_ready=False,
                reasons={
                    "search": reason,
                    "comparable": reason,
                    "report": reason,
                    "tax": reason,
                },
            )
        reasons: dict[str, str] = {}
        for cap in ("search", "comparable", "report", "tax"):
            r = readiness.reason_for(cap)
            if r:
                reasons[cap] = r
        return PropertyCapabilities(
            search_ready=readiness.search_ready,
            comparable_ready=readiness.comparable_ready,
            report_ready=readiness.report_ready,
            tax_impact_ready=readiness.tax_impact_ready,
            reasons=reasons,
        )


adapter = BrazosAdapter()
