"""Internal interpretation of coordinate evidence from a Brazoria parcel layer.

A property's position is a point inside its parcel's shape. The point is found in the layer's own
State Plane coordinate system and then converted to WGS84 longitude and latitude. The DBF's
X_COORD/Y_COORD columns are not read: they are 0 for thousands of BCAD's parcels.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from django.core.management.base import CommandError

Coordinate = tuple[Decimal, Decimal]

# Brazoria County with a margin: every parcel of BCAD's layer of 2026-09-09 lies within
# latitude 28.80 to 29.60 and longitude -95.88 to -95.05.
MIN_LATITUDE, MAX_LATITUDE = 28.7, 29.7
MIN_LONGITUDE, MAX_LONGITUDE = -96.0, -94.9


def normalize_prop_id(value: Any) -> str | None:
    """Return BCAD's canonical 12-digit property identifier, if usable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        normalized = int(value)
    else:
        try:
            normalized = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if normalized <= 0 or normalized >= 10**12:
        return None
    return str(normalized).zfill(12)


@dataclass(frozen=True, slots=True)
class GisCoordinateEvidence:
    """Normalized usable coordinates and source-quality metrics."""

    coordinates: Mapping[str, Coordinate]
    source_records: int
    usable_coordinate_records: int
    distinct_source_ids: int
    duplicate_source_ids: int
    invalid_coordinate_records: int
    repeated_source_ids: tuple[str, ...] = ()
    zero_id_records: int = 0
    unusable_id_records: int = 0

    @property
    def unambiguous_coordinates(self) -> dict[str, Coordinate]:
        """The coordinates of the properties that have exactly one parcel row."""
        repeated = set(self.repeated_source_ids)
        return {key: place for key, place in self.coordinates.items() if key not in repeated}


def _column(frame: Any, name: str) -> str | None:
    for column in frame.columns:
        if str(column).lower() == name.lower():
            return str(column)
    return None


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(math.isnan(value))
    except (TypeError, ValueError):
        return False


def _points_inside(shapes: Any) -> Any:
    """Return a point inside each parcel: its centre, or another point when that is outside.

    An invalid shape is repaired first. The point is missing or empty for a row without a shape,
    or with a shape that has no area to hold one.
    """
    import geopandas as gpd
    import shapely

    parcels = shapes.to_numpy().copy()
    invalid = ~shapely.is_valid(parcels)
    # "structure" keeps the area where parts overlap, and empties a polygon that has no area.
    parcels[invalid] = shapely.make_valid(
        parcels[invalid], method="structure", keep_collapsed=False
    )
    points = shapely.centroid(parcels)
    outside = ~shapely.contains(parcels, points)
    points[outside] = shapely.point_on_surface(parcels[outside])
    return gpd.GeoSeries(points, crs=shapes.crs)


def interpret_gis_coordinates(frame: Any) -> GisCoordinateEvidence:
    """Interpret one already-read BCAD parcel frame without publication policy."""
    prop_column = _column(frame, "prop_id")
    if prop_column is None:
        raise CommandError("BCAD parcel layer has no prop_id column.")
    if getattr(frame, "crs", None) is None:
        raise CommandError("BCAD parcel layer has no coordinate reference system.")
    if len(frame) == 0:
        return GisCoordinateEvidence(
            coordinates=MappingProxyType({}),
            source_records=0,
            usable_coordinate_records=0,
            distinct_source_ids=0,
            duplicate_source_ids=0,
            invalid_coordinate_records=0,
        )

    points = _points_inside(frame.geometry).to_crs(epsg=4326)
    normalized_ids: list[str] = []
    coordinates: dict[str, Coordinate] = {}
    invalid_coordinate_records = 0
    zero_id_records = 0
    unusable_id_records = 0
    for raw_prop_id, point in zip(frame[prop_column], points, strict=True):
        if _is_missing(raw_prop_id):
            zero_id_records += 1
            continue
        try:
            as_int = int(raw_prop_id)
        except (TypeError, ValueError, OverflowError):
            unusable_id_records += 1
            continue
        if as_int == 0:
            zero_id_records += 1
            continue
        prop_id = normalize_prop_id(raw_prop_id)
        if prop_id is None:
            unusable_id_records += 1
            continue
        normalized_ids.append(prop_id)
        if (
            point is None
            or point.is_empty
            or not (
                MIN_LATITUDE <= point.y <= MAX_LATITUDE
                and MIN_LONGITUDE <= point.x <= MAX_LONGITUDE
            )
        ):
            invalid_coordinate_records += 1
            continue
        coordinates[prop_id] = (Decimal(str(point.y)), Decimal(str(point.x)))

    counts = Counter(normalized_ids)
    repeated = tuple(sorted(key for key, count in counts.items() if count > 1))
    return GisCoordinateEvidence(
        coordinates=MappingProxyType(coordinates),
        source_records=len(frame),
        usable_coordinate_records=len(coordinates),
        distinct_source_ids=len(counts),
        duplicate_source_ids=len(repeated),
        invalid_coordinate_records=invalid_coordinate_records,
        repeated_source_ids=repeated,
        zero_id_records=zero_id_records,
        unusable_id_records=unusable_id_records,
    )
