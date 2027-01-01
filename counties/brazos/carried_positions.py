"""The positions that a Brazos import with parcel data keeps from the published snapshot (#636).

``enrich_brazos_address_points`` places homes that BCAD's parcel layer leaves out. An import that
loads the certified roll creates the properties again, so without this module one that also loads
the parcel layer would lose these homes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from django.db import connection
from django.db.models import Exists

from counties.brazos.address_point_enrichment import export_living_areas
from counties.brazos.column_limits import fits_column, limits_by_column
from counties.brazos.gis_refresh import COORDINATE_FIELDS
from counties.brazos.models import (
    BrazosPropertySnapshot,
    CoordinateSource,
    PropertyAccount,
    PropertyImprovement,
    PropertyImprovementDetail,
)
from counties.brazos.readiness import residential_improvements

SITUS_FIELDS = ("situs_address", "situs_city", "situs_zip")
CARRIED_SOURCES = (CoordinateSource.ADDRESS_POINT, CoordinateSource.STREET_GEOCODE)
#: Why a position is not carried, in the order in which the reasons are tried.
REASONS = (
    "not_in_roll",
    "no_residential_improvement",
    "in_parcel_layer",
    "address_changed",
    "living_area_too_large",
)


def published_placements() -> list[PropertyAccount]:
    """The homes of the active snapshot that were placed by their address.

    A candidate's tables start as a copy of the published ones, and loading the roll replaces the
    rows of its year. So read these before the roll is loaded.
    """
    snapshot = BrazosPropertySnapshot.objects.filter(is_active=True).first()
    if snapshot is None:
        return []
    return list(
        PropertyAccount.objects.filter(
            tax_year=snapshot.tax_year, coordinate_source__in=CARRIED_SOURCES
        ).only("prop_id", *SITUS_FIELDS, *COORDINATE_FIELDS)
    )


def carry_positions(placements: Sequence[PropertyAccount], tax_year: int) -> Mapping[str, int]:
    """Give the loaded properties of ``tax_year`` the positions of ``placements``, and count them.

    Run it once the roll and the parcel layer are loaded: a position from the layer always wins. A
    position keeps its source year. A living area is never copied, because the new certified export
    has its own.
    """
    if placements:
        _refresh_statistics()
    prop_ids = [placement.prop_id for placement in placements]
    accounts = {
        account.prop_id: account
        for account in PropertyAccount.objects.filter(tax_year=tax_year, prop_id__in=prop_ids)
    }
    residential = set(
        PropertyAccount.objects.filter(
            Exists(residential_improvements(tax_year)), tax_year=tax_year, prop_id__in=prop_ids
        ).values_list("prop_id", flat=True)
    )
    # Read before a position is written: it has only homes without one.
    areas = export_living_areas(tax_year) if placements else {}
    limits = limits_by_column(PropertyAccount)["living_area"]

    counts = dict.fromkeys(("placed", "carried", *REASONS), 0)
    counts["placed"] = len(placements)
    carried = []
    for placement in placements:
        account = accounts.get(placement.prop_id)
        if account is None:
            counts["not_in_roll"] += 1
        elif account.prop_id not in residential:
            counts["no_residential_improvement"] += 1
        elif account.latitude is not None and account.longitude is not None:
            counts["in_parcel_layer"] += 1
        elif any(getattr(account, name) != getattr(placement, name) for name in SITUS_FIELDS):
            counts["address_changed"] += 1
        elif not fits_column(areas.get(account.prop_id), limits):
            counts["living_area_too_large"] += 1
        else:
            for name in COORDINATE_FIELDS:
                setattr(account, name, getattr(placement, name))
            if account.living_area is None:
                account.living_area = areas.get(account.prop_id)
            carried.append(account)
    counts["carried"] = len(carried)
    # Small batches: the time of one statement grows with the square of its rows.
    PropertyAccount.objects.bulk_update(
        carried, [*COORDINATE_FIELDS, "living_area"], batch_size=200
    )
    return counts


def _refresh_statistics() -> None:
    """Let PostgreSQL count the loaded rows before it plans the next queries.

    Autovacuum can have counted the candidate's tables while they held only the published year. For
    another tax year PostgreSQL then expects one row, and reads the whole year again for each home:
    109 seconds instead of 0.1 for 3,300 homes among 40,000.
    """
    with connection.cursor() as cursor:
        for model in (PropertyAccount, PropertyImprovement, PropertyImprovementDetail):
            cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")
