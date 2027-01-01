"""Load GIS parcel coordinates from a shapefile into PropertyRecord.

Moved here from ``counties/harris/etl.py`` so the ETL pipeline no longer
reaches across a package boundary for a function that is logically a
pipeline load step. The orchestrator calls this when processing the GIS
data source (see the private execution behind ``run_harris_import``).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.db import connection, transaction

from counties.common.copy_text import CopyTextStream, escape_copy_text
from counties.common.import_source_digests import is_source_file
from counties.common.map_layers import read_map_layer
from counties.harris.models import PropertyRecord

logger = logging.getLogger(__name__)

try:
    import geopandas as gpd  # type: ignore

    GEOPANDAS_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    gpd = None  # type: ignore
    GEOPANDAS_AVAILABLE = False


def select_preferred_gis_shapefile(root: Path) -> Path | None:
    """Choose the best parcel layer from one extracted GIS root.

    One root only: merging roots by priority is how a stale layer could outrank a fresh one.
    """
    if not root.exists():
        return None
    shapefiles = list(root.rglob("*.shp"))

    if not shapefiles:
        geodatabases = [path for path in root.rglob("*.gdb") if path.is_dir()]
        if geodatabases:
            return min(
                geodatabases,
                key=lambda path: (0 if "parcels.gdb" in path.name.lower() else 1, len(path.parts)),
            )
        return None

    def priority(path: Path) -> tuple[int, int, int]:
        normalized = str(path).replace("\\", "/").lower()
        name = path.name.lower()
        return (
            2 if name == "parcelscity.shp" else 1 if "parcelscity" in name else 0,
            1 if "/gis/pdata/" in normalized else 0,
            -len(path.parts),
        )

    return max(shapefiles, key=priority)


def gis_layer_files(layer: Path) -> list[Path]:
    """Return a parcel layer's source files, sorted, because an import stores them in this order.

    They are every file in a geodatabase's folder, or the files that share a shapefile's name.
    """
    files: Iterable[Path]
    if layer.is_dir():
        files = layer.rglob("*")
    else:
        # Compared as text: in a glob pattern, the "[1]" of "Parcels[1].shp" matches only a "1".
        files = (path for path in layer.parent.iterdir() if path.name.startswith(f"{layer.stem}."))
    return sorted(path for path in files if is_source_file(path))


def layer_columns(names: Iterable[str]) -> tuple[str | None, str | None, str | None]:
    """The account, parcel and year columns among a layer's ``names``: the first that fits each."""
    names = list(names)

    def first(*accepted: str) -> str | None:
        return next((name for name in names if name.upper() in accepted), None)

    return (
        # HCAD renamed HCAD_NUM to HCAD_NUM_1 in its October 2026 parcel layer.
        first("HCAD_NUM", "HCAD_NUM_1", "ACCT", "ACCOUNT", "ACCOUNT_NUM", "ACCT_NUM"),
        first("PARCEL_ID", "PARCELID", "PRCL_ID", "HCAD_NUM", "HCAD_NUM_1"),
        first("TAX_YEAR", "TAXYEAR", "DATA_YEAR", "YEAR"),
    )


def read_parcel_layer(layer: Path) -> gpd.GeoDataFrame:
    """Read a layer's shapes and the columns that ``layer_columns`` finds.

    A layer without an account column is read whole, because its refusal names every column.
    """

    def choose(names: list[str]) -> list[str]:
        account_col, *others = layer_columns(names)
        if account_col is None:
            return names
        return [account_col, *(name for name in others if name is not None)]

    return read_map_layer(layer, gis_layer_files(layer), choose)


@dataclass(frozen=True)
class GisParcelInspection:
    coordinates: dict[str, tuple[float, float, str]] = field(repr=False)
    invalid: int
    skipped: int
    source_years: tuple[int, ...]
    # Accounts HCAD splits across differing shapes; each takes its union's centroid.
    merged_accounts: tuple[str, ...] = ()


def inspect_gis_parcels(
    shapefile_path: str, *, expected_source_year: int | None = None
) -> GisParcelInspection:
    """Inspect canonical parcel identities, coordinates, and recorded source years."""
    if not GEOPANDAS_AVAILABLE or gpd is None:
        raise ImportError(
            "geopandas is required to process GIS data. Install with: pip install geopandas pyogrio"
        )

    gdf = read_parcel_layer(Path(shapefile_path))
    if gdf.crs is None:
        raise ValueError("GIS coordinate reference system is missing")
    centroids = gdf.geometry.centroid
    if gdf.crs and gdf.crs.to_epsg() != 4326:
        centroids = centroids.to_crs(epsg=4326)

    gdf["latitude"] = centroids.y
    gdf["longitude"] = centroids.x

    account_col, parcel_col, year_column = layer_columns(gdf.columns)
    if account_col is None:
        raise ValueError(
            "Could not find account number column in shapefile. Available columns: "
            f"{list(gdf.columns)}"
        )

    updates_by_account: dict[str, tuple[float, float, str]] = {}
    invalid = skipped = 0
    source_years: set[int] = set()
    first_positions: dict[str, int] = {}
    split_positions: dict[str, list[int]] = {}
    for position, row in enumerate(gdf.itertuples(index=False)):
        if year_column is not None:
            raw_year = getattr(row, year_column)
            if raw_year is not None and str(raw_year).strip().lower() not in (
                "",
                "nan",
                "none",
                "<na>",
            ):
                try:
                    year = Decimal(str(raw_year))
                except InvalidOperation as exc:
                    raise ValueError("Invalid GIS source year") from exc
                if not year.is_finite() or year != year.to_integral_value():
                    raise ValueError("Invalid GIS source year")
                source_years.add(int(year))
                if expected_source_year is not None and year != expected_source_year:
                    raise ValueError(
                        f"GIS source year {year} differs from requested {expected_source_year}"
                    )
        account_num = str(getattr(row, account_col)).strip()
        if not account_num or account_num.lower() in ("nan", "none", "<na>"):
            invalid += 1
            continue
        if len(account_num) > 20:
            raise ValueError("GIS canonical account identity exceeds 20 characters")

        lat = getattr(row, "latitude", None)
        lon = getattr(row, "longitude", None)
        if (
            lat is None
            or lon is None
            or not math.isfinite(lat)
            or not math.isfinite(lon)
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
        ):
            invalid += 1
            continue

        parcel_raw = getattr(row, parcel_col) if parcel_col else ""
        parcel_id = str(parcel_raw).strip() if parcel_raw is not None else ""
        coordinates = (lat, lon, parcel_id)
        if account_num not in updates_by_account:
            updates_by_account[account_num] = coordinates
            first_positions[account_num] = position
            continue
        skipped += 1
        if account_num in split_positions:
            split_positions[account_num].append(position)
        elif updates_by_account[account_num] != coordinates:
            split_positions[account_num] = [first_positions[account_num], position]

    for account_num, positions in split_positions.items():
        updates_by_account[account_num] = _merged_coordinates(
            gdf, positions, parcel_col, crs_is_wgs84=gdf.crs.to_epsg() == 4326
        )

    return GisParcelInspection(
        updates_by_account,
        invalid,
        skipped,
        tuple(sorted(source_years)),
        tuple(sorted(split_positions)),
    )


def _merged_coordinates(
    gdf, positions: list[int], parcel_col: str | None, *, crs_is_wgs84: bool
) -> tuple[float, float, str]:
    """The centroid of the union of an account's distinct shapes, independent of file order."""
    import shapely

    shapes = {shape.wkb: shape for shape in gdf.geometry.iloc[positions]}
    union = shapely.union_all([shapes[key] for key in sorted(shapes)])
    centroid = union.centroid
    if not crs_is_wgs84:
        centroid = gpd.GeoSeries([centroid], crs=gdf.crs).to_crs(epsg=4326).iloc[0]
    parcel_ids = (
        sorted(str(gdf[parcel_col].iloc[position]).strip() for position in positions)
        if parcel_col
        else [""]
    )
    return (centroid.y, centroid.x, parcel_ids[0])


def translate_gis_parcels(shapefile_path: str) -> dict[str, tuple[float, float, str]]:
    """Translate without writing; preserve the existing coordinates-only contract."""
    return inspect_gis_parcels(shapefile_path).coordinates


def load_gis_parcels(
    shapefile_path: str,
    chunk_size: int = 5000,
    refresh_readiness: bool = True,
) -> int:
    """Load GIS parcel data from shapefile and update PropertyRecord with lat/long.

    Expected shapefile columns:
    - HCAD_NUM or ACCT or similar (account number)
    - Geometry (point or polygon centroid for lat/long)

    Returns number of records updated.
    """
    from .readiness import refresh_property_readiness

    updates_by_account = translate_gis_parcels(shapefile_path)
    total_updated = 0
    logger.info("Processing %s parcel records from %s", len(updates_by_account), shapefile_path)
    if not updates_by_account:
        logger.info("No valid GIS rows found in %s", shapefile_path)
        return 0

    if connection.vendor == "postgresql":
        # Set-based update: stage the parsed coordinates into a TEMP table via COPY,
        # then apply them with a single UPDATE ... FROM join on account_number.
        # This replaces a per-chunk bulk_update loop over ~1.2M rows (which emitted a
        # giant CASE statement per batch and maintained the lat/long/parcel_id indexes
        # row-by-row); the join-based update is roughly an order of magnitude faster.
        logger.info("Staging %s GIS updates for set-based apply", len(updates_by_account))

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("""
                CREATE TEMP TABLE _gis_staging (
                    account_number varchar(20) PRIMARY KEY,
                    latitude numeric,
                    longitude numeric,
                    parcel_id varchar(50)
                ) ON COMMIT DROP
                """)

            def _copy_rows() -> Iterable[str]:
                for account_num, (lat, lon, parcel_id) in updates_by_account.items():
                    safe_account = escape_copy_text(account_num)
                    safe_parcel_id = escape_copy_text(parcel_id[:50])
                    yield f"{safe_account}\t{lat}\t{lon}\t{safe_parcel_id}\n"

            cursor.copy_expert(
                "COPY _gis_staging (account_number, latitude, longitude, parcel_id) "
                "FROM STDIN WITH (FORMAT text)",
                CopyTextStream(iter(_copy_rows())),
            )

            # Only overwrite parcel_id when the staged value is non-empty, preserving the
            # prior behavior where a blank shapefile parcel id did not clobber existing data.
            cursor.execute("""
                UPDATE data_propertyrecord AS p
                SET latitude = s.latitude,
                    longitude = s.longitude,
                    parcel_id = CASE WHEN s.parcel_id <> '' THEN s.parcel_id ELSE p.parcel_id END
                FROM _gis_staging AS s
                WHERE p.account_number = s.account_number
                  AND p.is_residential
                """)
            total_updated = cursor.rowcount
    else:
        batch: list[PropertyRecord] = []
        properties = PropertyRecord.objects.filter(
            account_number__in=updates_by_account.keys(),
            is_residential=True,
        ).only("id", "account_number", "latitude", "longitude", "parcel_id")

        with transaction.atomic():
            for prop in properties.iterator(chunk_size=chunk_size):
                update = updates_by_account.get(prop.account_number)
                if not update:
                    continue
                lat, lon, parcel_id = update

                prop.latitude = lat
                prop.longitude = lon
                if parcel_id:
                    prop.parcel_id = parcel_id
                batch.append(prop)

                if len(batch) >= chunk_size:
                    PropertyRecord.objects.bulk_update(
                        batch,
                        ["latitude", "longitude", "parcel_id"],
                        batch_size=chunk_size,
                    )
                    total_updated += len(batch)
                    logger.info("Updated %s properties with GIS data...", total_updated)
                    batch.clear()

            if batch:
                PropertyRecord.objects.bulk_update(
                    batch,
                    ["latitude", "longitude", "parcel_id"],
                    batch_size=chunk_size,
                )
                total_updated += len(batch)

    logger.info("Completed: Updated %s properties with GIS coordinates", total_updated)
    if refresh_readiness:
        refresh_property_readiness()
    return total_updated
