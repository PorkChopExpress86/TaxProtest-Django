"""Internal interpretation of coordinate evidence from a BCAD GIS frame."""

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
    #: The identifiers that more than one parcel row has, in order. ``coordinates`` has the place of
    #: the last row with usable coordinates, if any, for such a property:
    #: ``unambiguous_coordinates`` leaves it out.
    repeated_source_ids: tuple[str, ...] = ()

    @property
    def unambiguous_coordinates(self) -> dict[str, Coordinate]:
        """The coordinates of the properties that have exactly one parcel row."""
        repeated = set(self.repeated_source_ids)
        return {key: place for key, place in self.coordinates.items() if key not in repeated}


def interpret_gis_coordinates(frame: Any) -> GisCoordinateEvidence:
    """Interpret one already-read BCAD parcel frame without publication policy."""
    if "PROP_ID" not in frame:
        raise CommandError("BCAD GIS source has no PROP_ID column.")
    if frame.crs is None:
        raise CommandError("BCAD GIS source has no coordinate reference system.")
    if len(frame) == 0:
        return GisCoordinateEvidence(
            coordinates=MappingProxyType({}),
            source_records=0,
            usable_coordinate_records=0,
            distinct_source_ids=0,
            duplicate_source_ids=0,
            invalid_coordinate_records=0,
        )

    centroids = frame.geometry.centroid
    if frame.crs.to_epsg() != 4326:
        centroids = centroids.to_crs(epsg=4326)

    normalized_ids: list[str] = []
    coordinates: dict[str, Coordinate] = {}
    invalid_coordinate_records = 0
    for raw_prop_id, point in zip(frame["PROP_ID"], centroids, strict=True):
        prop_id = normalize_prop_id(raw_prop_id)
        if prop_id is None:
            continue
        normalized_ids.append(prop_id)
        if point is None or point.is_empty:
            invalid_coordinate_records += 1
            continue
        try:
            latitude = Decimal(str(point.y))
            longitude = Decimal(str(point.x))
        except (ArithmeticError, ValueError):
            invalid_coordinate_records += 1
            continue
        if (
            not latitude.is_finite()
            or not longitude.is_finite()
            or not (-90 <= latitude <= 90 and -180 <= longitude <= 180)
        ):
            invalid_coordinate_records += 1
            continue
        coordinates[prop_id] = (latitude, longitude)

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
    )
