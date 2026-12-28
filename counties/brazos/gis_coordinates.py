"""Internal interpretation of coordinate evidence from a BCAD GIS frame."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from django.core.management.base import CommandError

Coordinate = tuple[Decimal, Decimal]


def _whole_number(value: Any) -> int | None:
    """Return the whole number that a ``PROP_ID`` holds, if it holds one.

    A column of whole numbers with a blank is read as decimals, so ``10013.0`` is one as a number.
    It is not one as text: BCAD's ids are whole numbers, so such text means a changed layout.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def normalize_prop_id(value: Any) -> str | None:
    """Return BCAD's canonical 12-digit property identifier, if usable."""
    number = _whole_number(value)
    if number is None or not 0 < number < 10**12:
        return None
    return str(number).zfill(12)


@dataclass(frozen=True, slots=True)
class GisCoordinateEvidence:
    """Normalized usable coordinates and source-quality metrics."""

    coordinates: Mapping[str, Coordinate]
    source_records: int
    usable_coordinate_records: int
    distinct_source_ids: int
    duplicate_source_ids: int
    invalid_coordinate_records: int
    #: Parcel rows that belong to no property: their ``PROP_ID`` is 0.
    zero_id_records: int
    #: Parcel rows whose ``PROP_ID`` is neither 0 nor usable, such as a blank or a negative number.
    unusable_id_records: int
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
            zero_id_records=0,
            unusable_id_records=0,
        )

    centroids = frame.geometry.centroid
    if frame.crs.to_epsg() != 4326:
        centroids = centroids.to_crs(epsg=4326)

    normalized_ids: list[str] = []
    coordinates: dict[str, Coordinate] = {}
    invalid_coordinate_records = zero_id_records = unusable_id_records = 0
    for raw_prop_id, point in zip(frame["PROP_ID"], centroids, strict=True):
        prop_id = normalize_prop_id(raw_prop_id)
        if prop_id is None:
            if _whole_number(raw_prop_id) == 0:
                zero_id_records += 1
            else:
                unusable_id_records += 1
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
        zero_id_records=zero_id_records,
        unusable_id_records=unusable_id_records,
        repeated_source_ids=repeated,
    )
