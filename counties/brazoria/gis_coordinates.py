"""Internal interpretation of coordinate evidence from a Brazoria parcel layer.

A property's position is a point inside its parcel's shape. The point is found in the State Plane
coordinate system of BCAD's layer (EPSG:2278) and then converted to WGS84 longitude and latitude.
The DBF's X_COORD/Y_COORD columns are not read: they are 0 for thousands of BCAD's parcels.

A property with several parcels has the position of its largest one when all of them lie within
500 metres of each other. Otherwise it has none, also when one of them has no usable point.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from types import MappingProxyType
from typing import Any

from django.core.management.base import CommandError

Coordinate = tuple[Decimal, Decimal]

STATE_PLANE = 2278  # EPSG code; its unit is the US survey foot, 1200/3937 of a metre.
#: How far apart the parcels of one property may lie: 500 metres, in feet.
MAX_PARCEL_DISTANCE = 500 * 3937 / 1200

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
    def unplaced_repeated_ids(self) -> tuple[str, ...]:
        """The properties that have several parcel rows and no position."""
        return tuple(key for key in self.repeated_source_ids if key not in self.coordinates)


@dataclass(frozen=True, slots=True)
class _Parcel:
    """One parcel row: the point inside it in feet, its area, and its position.

    Without a usable position the point means nothing.
    """

    point: tuple[float, float]
    area: float
    position: Coordinate | None


def find_column(columns: Iterable[Any], name: str) -> str | None:
    """The first of a layer's ``columns`` that is called ``name`` in any letter case."""
    for column in columns:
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


def _points_and_areas(shapes: Any) -> tuple[Any, Any]:
    """Return a point inside each parcel and its area.

    The point is the parcel's centre, or another point when that is outside. An invalid shape is
    repaired first. The point is missing or empty for a row without a shape, or with a shape that
    has no area to hold one.
    """
    import geopandas as gpd
    import numpy as np
    import shapely

    parcels = shapes.to_numpy().copy()
    # A shape that could not be converted to these coordinates has infinite ones, and cannot be
    # repaired.
    parcels[np.isinf(shapely.bounds(parcels)).any(axis=1)] = None
    invalid = ~shapely.is_valid(parcels)
    # "structure" keeps the area where parts overlap, and empties a polygon that has no area.
    parcels[invalid] = shapely.make_valid(
        parcels[invalid], method="structure", keep_collapsed=False
    )
    points = shapely.centroid(parcels)
    outside = ~shapely.contains(parcels, points)
    points[outside] = shapely.point_on_surface(parcels[outside])
    return gpd.GeoSeries(points, crs=shapes.crs), shapely.area(parcels)


def _usable_position(point: Any) -> Coordinate | None:
    """The WGS84 point as latitude and longitude, unless it is missing or outside the county."""
    if (
        point is None
        or point.is_empty
        or not (
            MIN_LATITUDE <= point.y <= MAX_LATITUDE and MIN_LONGITUDE <= point.x <= MAX_LONGITUDE
        )
    ):
        return None
    return Decimal(str(point.y)), Decimal(str(point.x))


def _property_position(parcels: list[_Parcel]) -> Coordinate | None:
    """The position of the largest parcel, or None when the parcels do not lie together."""
    positions = [parcel.position for parcel in parcels if parcel.position is not None]
    if len(positions) < len(parcels):
        return None
    if any(
        math.dist(one.point, other.point) > MAX_PARCEL_DISTANCE
        for one, other in combinations(parcels, 2)
    ):
        return None
    # Of parcels with the same area, the southernmost and then the westernmost.
    _, position = min(
        (-parcel.area, position) for parcel, position in zip(parcels, positions, strict=True)
    )
    return position


def interpret_gis_coordinates(frame: Any) -> GisCoordinateEvidence:
    """Interpret one already-read BCAD parcel frame without publication policy."""
    prop_column = find_column(frame.columns, "prop_id")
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

    points, areas = _points_and_areas(frame.geometry.to_crs(epsg=STATE_PLANE))
    parcels: dict[str, list[_Parcel]] = defaultdict(list)
    invalid_coordinate_records = 0
    zero_id_records = 0
    unusable_id_records = 0
    for raw_prop_id, point, area, converted in zip(
        frame[prop_column], points, areas, points.to_crs(epsg=4326), strict=True
    ):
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
        position = _usable_position(converted)
        if position is None:
            invalid_coordinate_records += 1
        place = (0.0, 0.0) if position is None else (point.x, point.y)
        parcels[prop_id].append(_Parcel(place, area, position))

    positions = {prop_id: _property_position(rows) for prop_id, rows in parcels.items()}
    coordinates = {key: place for key, place in positions.items() if place is not None}
    repeated = tuple(sorted(key for key, rows in parcels.items() if len(rows) > 1))
    return GisCoordinateEvidence(
        coordinates=MappingProxyType(coordinates),
        source_records=len(frame),
        usable_coordinate_records=len(coordinates),
        distinct_source_ids=len(parcels),
        duplicate_source_ids=len(repeated),
        invalid_coordinate_records=invalid_coordinate_records,
        repeated_source_ids=repeated,
        zero_id_records=zero_id_records,
        unusable_id_records=unusable_id_records,
    )
