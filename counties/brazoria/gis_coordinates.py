"""Internal interpretation of coordinate evidence from a Brazoria parcel layer.

BCAD's PARCELS_W_OWNER DBF carries X_COORD/Y_COORD longitude/latitude values in
WGS84 degrees even though the polygon geometry has a State Plane projection; this
module reads those attributes directly and never reprojects geometry.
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


def interpret_gis_coordinates(frame: Any) -> GisCoordinateEvidence:
    """Interpret one already-read BCAD parcel frame without publication policy."""
    prop_column = _column(frame, "prop_id")
    x_column = _column(frame, "X_COORD")
    y_column = _column(frame, "Y_COORD")
    if prop_column is None:
        raise CommandError("BCAD parcel layer has no prop_id column.")
    if x_column is None or y_column is None:
        raise CommandError("BCAD parcel layer has no X_COORD/Y_COORD coordinate columns.")
    if len(frame) == 0:
        return GisCoordinateEvidence(
            coordinates=MappingProxyType({}),
            source_records=0,
            usable_coordinate_records=0,
            distinct_source_ids=0,
            duplicate_source_ids=0,
            invalid_coordinate_records=0,
        )

    normalized_ids: list[str] = []
    coordinates: dict[str, Coordinate] = {}
    invalid_coordinate_records = 0
    zero_id_records = 0
    unusable_id_records = 0
    for raw_prop_id, raw_x, raw_y in zip(
        frame[prop_column], frame[x_column], frame[y_column], strict=True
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
        normalized_ids.append(prop_id)
        if _is_missing(raw_x) or _is_missing(raw_y):
            invalid_coordinate_records += 1
            continue
        try:
            longitude = Decimal(str(raw_x))
            latitude = Decimal(str(raw_y))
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
        zero_id_records=zero_id_records,
        unusable_id_records=unusable_id_records,
    )
