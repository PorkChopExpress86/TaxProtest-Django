"""Isolated, repeatable Harris ETL staging benchmark on real extracted HCAD files.

Runs entirely against a disposable ``harris_bench_<uuid>`` PostgreSQL schema (never
touching ``public`` tables, ``ImportCandidate`` rows, or any existing candidate schema)
and drops the schema plus temporary TSV files unconditionally in ``finally`` blocks.

Usage:
    docker exec -i taxprotest-web python - < scripts/benchmark_harris_etl.py
    docker exec -i taxprotest-web python - --runs 3 --gis-runs 3 < scripts/benchmark_harris_etl.py
    docker exec -i taxprotest-web python - --sha-runs 1 --runs 1 --gis-runs 1 \
        --maintenance-work-mem 64MB,256MB,1GB < scripts/benchmark_harris_etl.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import statistics
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "taxprotest.settings")
django.setup()

from django.db import connection, transaction  # noqa: E402

from counties.harris.etl_pipeline.fixtures_aggregator import FixturesAggregator  # noqa: E402
from counties.harris.etl_pipeline.gis_loader import _merged_coordinates  # noqa: E402
from counties.harris.etl_pipeline.persistence import (  # noqa: E402
    _DATASET_CONTRACTS,
    CopyPersistenceAdapter,
    PersistenceDataset,
    _ValidatedRows,
)
from counties.harris.etl_pipeline.row_reader import (  # noqa: E402
    RowResult,
    iter_building_rows,
    iter_extra_feature_rows,
    iter_property_rows,
)

BENCH_SCHEMA_RE = re.compile(r"^harris_bench_[0-9a-f]{32}$")
PUBLIC_TABLES = (
    "data_propertyrecord",
    "data_buildingdetail",
    "data_extrafeature",
    "data_importcandidate",
)
HARRIS_TABLES = (
    "data_propertyrecord",
    "data_buildingdetail",
    "data_extrafeature",
)
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class SourcePaths:
    extract_root: Path
    real_acct: Path
    fixtures: Path
    building_res: Path
    extra_features: tuple[Path, ...]
    parcels_gdb: Path

    @property
    def tabular_files(self) -> tuple[Path, ...]:
        return (self.real_acct, self.fixtures, self.building_res, *self.extra_features)


@dataclass
class PhaseStats:
    name: str
    category: str
    samples: list[float] = field(default_factory=list)

    def add(self, seconds: float) -> None:
        self.samples.append(seconds)

    @property
    def median(self) -> float:
        return statistics.median(self.samples) if self.samples else 0.0

    @property
    def minimum(self) -> float:
        return min(self.samples) if self.samples else 0.0

    @property
    def maximum(self) -> float:
        return max(self.samples) if self.samples else 0.0


def _validate_bench_schema(schema: str) -> str:
    if not BENCH_SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"Refusing to operate on non-benchmark schema: {schema!r}")
    return schema


def _drop_bench_schema(schema: str) -> None:
    _validate_bench_schema(schema)
    connection.close_if_unusable_or_obsolete()
    with connection.cursor() as cursor:
        cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _public_snapshot() -> dict[str, Any]:
    counts: dict[str, int] = {}
    with connection.cursor() as cursor:
        for table in PUBLIC_TABLES:
            cursor.execute(f'SELECT COUNT(*) FROM "public"."{table}"')
            counts[table] = int(cursor.fetchone()[0])
        cursor.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name LIKE 'harris_bench_%' ORDER BY 1"
        )
        bench_schemas = [row[0] for row in cursor.fetchall()]
    return {"counts": counts, "bench_schemas": bench_schemas}


def _resolve_sources(extract_root: Path) -> SourcePaths:
    real_acct = extract_root / "Real_acct_owner" / "real_acct.txt"
    fixtures = extract_root / "Real_building_land" / "fixtures.txt"
    building_res = extract_root / "Real_building_land" / "building_res.txt"
    extra_features = tuple(
        sorted((extract_root / "Real_building_land").glob("extra_features_detail*.txt"))
    )
    parcels_gdb = extract_root / "Parcels" / "Parcels" / "Parcels.gdb"

    missing: list[str] = []
    for path in (real_acct, fixtures, building_res):
        if not path.is_file():
            missing.append(str(path))
    if not extra_features:
        missing.append(str(extract_root / "Real_building_land" / "extra_features_detail*.txt"))
    if not parcels_gdb.is_dir():
        missing.append(str(parcels_gdb))
    if missing:
        raise FileNotFoundError("Missing required HCAD source(s): " + ", ".join(missing))

    return SourcePaths(
        extract_root=extract_root,
        real_acct=real_acct,
        fixtures=fixtures,
        building_res=building_res,
        extra_features=extra_features,
        parcels_gdb=parcels_gdb,
    )


def _read_loadavg() -> str:
    try:
        return Path("/proc/loadavg").read_text(encoding="ascii").strip()
    except OSError:
        return "unavailable"


def _pg_settings() -> dict[str, str]:
    keys = (
        "server_version",
        "shared_buffers",
        "work_mem",
        "maintenance_work_mem",
        "max_parallel_maintenance_workers",
        "synchronous_commit",
        "wal_level",
        "effective_cache_size",
        "max_wal_size",
    )
    result: dict[str, str] = {}
    with connection.cursor() as cursor:
        for key in keys:
            cursor.execute(f"SHOW {key}")
            result[key] = str(cursor.fetchone()[0])
    return result


def _library_versions() -> dict[str, str]:
    import geopandas
    import psycopg2
    import pyogrio
    import shapely

    return {
        "python": sys.version.split()[0],
        "geopandas": str(geopandas.__version__),
        "pyogrio": str(pyogrio.__version__),
        "shapely": str(shapely.__version__),
        "psycopg2": str(psycopg2.__version__),
    }


def _sha256_pass(paths: tuple[Path, ...]) -> tuple[int, dict[str, str]]:
    total_bytes = 0
    digests: dict[str, str] = {}
    for path in paths:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
                total_bytes += len(chunk)
                digest.update(chunk)
        digests[path.name] = digest.hexdigest()
    return total_bytes, digests


def _count_rows(rows: Iterator[RowResult]) -> dict[str, int]:
    loadable = invalid = skipped = 0
    for row in rows:
        if row.skip:
            skipped += 1
        elif row.invalid:
            invalid += 1
        else:
            loadable += 1
    return {"loadable": loadable, "invalid": invalid, "skipped": skipped}


def _write_validated_tsv(
    dataset: PersistenceDataset,
    raw_rows: Iterator[RowResult],
    out_path: Path,
    *,
    timestamp_iso: str,
    batch_id: str,
) -> dict[str, int]:
    validated = _ValidatedRows(dataset, raw_rows)
    metadata_values: tuple[str, ...]
    if dataset is PersistenceDataset.PROPERTY:
        metadata_values = (timestamp_iso, timestamp_iso)
    else:
        metadata_values = (timestamp_iso, batch_id, timestamp_iso, timestamp_iso)

    copy_value = CopyPersistenceAdapter._copy_value
    written = 0
    bytes_written = 0
    with open(out_path, "wb") as out_fh:
        for row in validated:
            line = (
                "\t".join(copy_value(value) for value in (*row.values, *metadata_values)) + "\n"
            ).encode("utf-8")
            out_fh.write(line)
            bytes_written += len(line)
            written += 1
    return {
        "candidates": validated.candidates,
        "invalid": validated.invalid,
        "skipped": validated.skipped,
        "written": written,
        "bytes": bytes_written,
    }


def _dataset_columns(dataset: PersistenceDataset) -> list[str]:
    contract = _DATASET_CONTRACTS[dataset]
    return [*contract.field_order, *contract.metadata_fields]


def _create_preindexed_schema(schema: str) -> None:
    _validate_bench_schema(schema)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f'CREATE SCHEMA "{schema}"')
        for table in HARRIS_TABLES:
            cursor.execute(
                f'CREATE TABLE "{schema}"."{table}" (LIKE "public"."{table}" INCLUDING ALL)'
            )
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [f"{schema}.{table}"])
            if cursor.fetchone()[0] is None:
                seq = f"{table}_id_seq"
                cursor.execute(
                    f'CREATE SEQUENCE "{schema}"."{seq}" OWNED BY "{schema}"."{table}".id'
                )
                cursor.execute(
                    f'ALTER TABLE "{schema}"."{table}" ALTER COLUMN id '
                    f"SET DEFAULT nextval(%s::regclass)",
                    [f"{schema}.{seq}"],
                )
        for source_table in ("data_buildingdetail", "data_extrafeature"):
            cursor.execute(
                f'ALTER TABLE "{schema}"."{source_table}" '
                f'ADD FOREIGN KEY ("property_id") '
                f'REFERENCES "{schema}"."data_propertyrecord"("id") '
                f"DEFERRABLE INITIALLY DEFERRED"
            )


def _create_unique_only_schema(schema: str) -> list[tuple[str, str, str]]:
    """Create the pre-indexed schema, then drop what candidate staging defers (#218).

    Keys, unique constraints and foreign keys stay, as in
    ``counties.common.candidate_staging.defer_secondary_indexes``. Returns the dropped
    ``(table, indexname, indexdef)`` entries to build after loading.
    """
    _create_preindexed_schema(schema)
    deferred: list[tuple[str, str, str]] = []
    with transaction.atomic(), connection.cursor() as cursor:
        for table in HARRIS_TABLES:
            cursor.execute(
                "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s::regclass "
                "AND NOT i.indisunique AND NOT EXISTS "
                "(SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid) ORDER BY 1",
                [f'"{schema}"."{table}"'],
            )
            for name, indexdef in cursor.fetchall():
                deferred.append((table, str(name), str(indexdef)))
                cursor.execute(f'DROP INDEX "{schema}"."{name}"')
    return deferred


def _copy_tsv_to_temp(
    cursor: Any,
    dataset: PersistenceDataset,
    tsv_path: Path,
) -> tuple[str, str]:
    columns = _dataset_columns(dataset)
    quoted_columns = ", ".join(connection.ops.quote_name(col) for col in columns)
    staging_table = connection.ops.quote_name(_DATASET_CONTRACTS[dataset].staging_table)
    model_table = _table_for_dataset(dataset)
    cursor.execute(f"DROP TABLE IF EXISTS pg_temp.{staging_table}")
    cursor.execute(
        f"CREATE TEMPORARY TABLE {staging_table} ON COMMIT DROP AS "
        f'SELECT {quoted_columns} FROM "public"."{model_table}" WHERE FALSE'
    )
    with open(tsv_path, "rb") as fh:
        cursor.copy_expert(
            f"COPY {staging_table} ({quoted_columns}) FROM STDIN WITH (FORMAT text)",
            fh,
        )
    return staging_table, quoted_columns


def _load_account_map(schema: str) -> dict[str, int]:
    _validate_bench_schema(schema)
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT account_number, id FROM "{schema}"."data_propertyrecord" '
            f"WHERE is_residential = true"
        )
        return {str(acct): int(prop_id) for acct, prop_id in cursor.fetchall()}


def _table_for_dataset(dataset: PersistenceDataset) -> str:
    return {
        PersistenceDataset.PROPERTY: "data_propertyrecord",
        PersistenceDataset.BUILDING: "data_buildingdetail",
        PersistenceDataset.EXTRA_FEATURE: "data_extrafeature",
    }[dataset]


def _stage_copy_and_insert(
    schema: str,
    dataset: PersistenceDataset,
    tsv_path: Path,
    *,
    with_conflict_clause: bool = True,
) -> dict[str, float | int]:
    _validate_bench_schema(schema)
    table = _table_for_dataset(dataset)
    conflict_sql = " ON CONFLICT DO NOTHING" if with_conflict_clause else ""
    with transaction.atomic(), connection.cursor() as cursor:
        t0 = time.perf_counter()
        staging_table, quoted_columns = _copy_tsv_to_temp(cursor, dataset, tsv_path)
        t1 = time.perf_counter()
        cursor.execute(
            f'INSERT INTO "{schema}"."{table}" ({quoted_columns}) '
            f"SELECT {quoted_columns} FROM {staging_table}{conflict_sql}"
        )
        loaded = int(cursor.rowcount)
        t2 = time.perf_counter()
    return {"copy_s": t1 - t0, "insert_s": t2 - t1, "loaded": loaded}


def _analyze_tables(schema: str) -> dict[str, float]:
    _validate_bench_schema(schema)
    timings: dict[str, float] = {}
    with connection.cursor() as cursor:
        for table in HARRIS_TABLES:
            t0 = time.perf_counter()
            cursor.execute(f'ANALYZE "{schema}"."{table}"')
            timings[table] = time.perf_counter() - t0
    return timings


def _gis_inspect_split(
    gdb_path: Path,
) -> tuple[dict[str, tuple[float, float, str]], dict[str, Any]]:
    """Mirror counties/harris/etl_pipeline/gis_loader.py::inspect_gis_parcels in timed phases."""
    import geopandas as gpd  # type: ignore[import-untyped]

    t0 = time.perf_counter()
    gdf = gpd.read_file(str(gdb_path))
    t1 = time.perf_counter()

    if gdf.crs is None:
        raise ValueError("GIS coordinate reference system is missing")
    crs_is_wgs84 = gdf.crs.to_epsg() == 4326
    centroids = gdf.geometry.centroid
    if not crs_is_wgs84:
        centroids = centroids.to_crs(epsg=4326)
    gdf["latitude"] = centroids.y
    gdf["longitude"] = centroids.x
    t2 = time.perf_counter()

    account_col = next(
        (
            column
            for column in gdf.columns
            if column.upper()
            in {"HCAD_NUM", "HCAD_NUM_1", "ACCT", "ACCOUNT", "ACCOUNT_NUM", "ACCT_NUM"}
        ),
        None,
    )
    if account_col is None:
        raise ValueError(f"Could not find account column. Available: {list(gdf.columns)}")
    parcel_col = next(
        (
            column
            for column in gdf.columns
            if column.upper() in {"PARCEL_ID", "PARCELID", "PRCL_ID", "HCAD_NUM", "HCAD_NUM_1"}
        ),
        None,
    )
    year_column = next(
        (
            column
            for column in gdf.columns
            if column.lower() in ("tax_year", "taxyear", "data_year", "year")
        ),
        None,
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

    t3 = time.perf_counter()
    for account_num, positions in split_positions.items():
        updates_by_account[account_num] = _merged_coordinates(
            gdf, positions, parcel_col, crs_is_wgs84=crs_is_wgs84
        )
    t4 = time.perf_counter()

    # Never attach raw coordinates to the metrics dict.
    metrics: dict[str, Any] = {
        "read_file_s": t1 - t0,
        "centroid_to_crs_s": t2 - t1,
        "python_loop_s": t3 - t2,
        "merge_split_s": t4 - t3,
        "total_s": t4 - t0,
        "raw_rows": int(len(gdf)),
        "valid_accounts": len(updates_by_account),
        "invalid": invalid,
        "skipped": skipped,
        "merged_accounts": len(split_positions),
        "source_years": sorted(source_years),
        "account_col": account_col,
        "parcel_col": parcel_col,
        "year_column": year_column,
        "crs": str(gdf.crs),
    }
    return updates_by_account, metrics


def _gis_db_apply_to_bench(
    schema: str,
    updates_by_account: dict[str, tuple[float, float, str]],
    tsv_path: Path,
) -> dict[str, float | int]:
    _validate_bench_schema(schema)
    copy_value = CopyPersistenceAdapter._copy_value
    t0 = time.perf_counter()
    with open(tsv_path, "wb") as fh:
        for account_num, (lat, lon, parcel_id) in updates_by_account.items():
            safe_account = copy_value(account_num)
            safe_parcel = copy_value(parcel_id[:50])
            fh.write(f"{safe_account}\t{lat}\t{lon}\t{safe_parcel}\n".encode())
    t1 = time.perf_counter()
    return {"format_s": t1 - t0, **_gis_db_copy_update(schema, tsv_path)}


def _gis_db_copy_update(schema: str, tsv_path: Path) -> dict[str, float | int]:
    _validate_bench_schema(schema)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS pg_temp._gis_staging")
        cursor.execute("""
            CREATE TEMP TABLE _gis_staging (
                account_number varchar(20) PRIMARY KEY,
                latitude numeric,
                longitude numeric,
                parcel_id varchar(50)
            ) ON COMMIT DROP
            """)
        t2 = time.perf_counter()
        with open(tsv_path, "rb") as fh:
            cursor.copy_expert(
                "COPY _gis_staging (account_number, latitude, longitude, parcel_id) "
                "FROM STDIN WITH (FORMAT text)",
                fh,
            )
        t3 = time.perf_counter()
        cursor.execute(f"""
            UPDATE "{schema}"."data_propertyrecord" AS p
            SET latitude = s.latitude,
                longitude = s.longitude,
                parcel_id = CASE WHEN s.parcel_id <> '' THEN s.parcel_id ELSE p.parcel_id END
            FROM _gis_staging AS s
            WHERE p.account_number = s.account_number
              AND p.is_residential
            """)
        updated = int(cursor.rowcount)
        t4 = time.perf_counter()
    return {
        "copy_s": t3 - t2,
        "update_s": t4 - t3,
        "updated": updated,
    }


def _readiness_refresh_bench(schema: str) -> dict[str, float | int]:
    _validate_bench_schema(schema)
    t0 = time.perf_counter()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE "{schema}"."data_propertyrecord" '
            "SET is_data_ready = false WHERE is_data_ready = true"
        )
        cleared = int(cursor.rowcount)
        cursor.execute(f"""
            UPDATE "{schema}"."data_propertyrecord"
            SET is_data_ready = true
            FROM (
                SELECT DISTINCT property_id
                FROM "{schema}"."data_buildingdetail"
                WHERE is_active = true
                  AND bedrooms IS NOT NULL
                  AND bathrooms IS NOT NULL
            ) b
            WHERE "{schema}"."data_propertyrecord".id = b.property_id
              AND "{schema}"."data_propertyrecord".is_residential = true
            """)
        ready = int(cursor.rowcount)
    return {"seconds": time.perf_counter() - t0, "cleared": cleared, "ready": ready}


@contextmanager
def _disposable_schema(prefix: str = "harris_bench_") -> Iterator[str]:
    schema = _validate_bench_schema(f"{prefix}{uuid.uuid4().hex}")
    try:
        yield schema
    finally:
        _drop_bench_schema(schema)


def _timed(stats: PhaseStats, fn: Callable[[], Any]) -> Any:
    t0 = time.perf_counter()
    result = fn()
    stats.add(time.perf_counter() - t0)
    return result


def _run_benchmark(
    sources: SourcePaths,
    *,
    sha_runs: int,
    runs: int,
    gis_runs: int,
    run_deferred_index: bool,
    maintenance_work_mem: tuple[str, ...] = ("64MB",),
) -> dict[str, Any]:
    before = _public_snapshot()
    start_iso = datetime.now(UTC).isoformat()
    phases: dict[str, PhaseStats] = {
        "sha256_all_tabular": PhaseStats("sha256_all_tabular", "Disk/Hash"),
        "fixtures_load": PhaseStats("fixtures_load", "Python Parse"),
        "parse_property_only": PhaseStats("parse_property_only", "Python Parse"),
        "parse_building_only": PhaseStats("parse_building_only", "Python Parse"),
        "parse_extra_features_only": PhaseStats("parse_extra_features_only", "Python Parse"),
        "tsv_property_parse_and_format": PhaseStats(
            "tsv_property_parse_and_format", "Python Parse+Format"
        ),
        "tsv_building_parse_and_format": PhaseStats(
            "tsv_building_parse_and_format", "Python Parse+Format"
        ),
        "tsv_extra_features_parse_and_format": PhaseStats(
            "tsv_extra_features_parse_and_format", "Python Parse+Format"
        ),
        "schema_ddl_preindexed": PhaseStats("schema_ddl_preindexed", "Postgres DDL/Index"),
        "copy_property_temp": PhaseStats("copy_property_temp", "Postgres COPY"),
        "insert_property_indexed": PhaseStats("insert_property_indexed", "Postgres INSERT+Idx"),
        "load_account_map": PhaseStats("load_account_map", "Postgres Read"),
        "copy_building_temp": PhaseStats("copy_building_temp", "Postgres COPY"),
        "insert_building_indexed": PhaseStats("insert_building_indexed", "Postgres INSERT+Idx"),
        "copy_extra_features_temp": PhaseStats("copy_extra_features_temp", "Postgres COPY"),
        "insert_extra_features_indexed": PhaseStats(
            "insert_extra_features_indexed", "Postgres INSERT+Idx"
        ),
        "analyze_all": PhaseStats("analyze_all", "Postgres ANALYZE"),
        "gis_read_file": PhaseStats("gis_read_file", "GDAL/pyogrio C"),
        "gis_centroid_to_crs": PhaseStats("gis_centroid_to_crs", "GEOS/PROJ C"),
        "gis_python_loop": PhaseStats("gis_python_loop", "Python GIS"),
        "gis_merge_split": PhaseStats("gis_merge_split", "Python/Shapely GIS"),
        "gis_tsv_format": PhaseStats("gis_tsv_format", "Python GIS"),
        "gis_db_copy": PhaseStats("gis_db_copy", "Postgres COPY"),
        "gis_db_update": PhaseStats("gis_db_update", "Postgres UPDATE+Idx"),
        "readiness_refresh": PhaseStats("readiness_refresh", "Postgres UPDATE+Idx"),
    }
    counts: dict[str, Any] = {}
    errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="harris_bench_") as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        prop_tsv = tmpdir / "property.tsv"
        bldg_tsv = tmpdir / "building.tsv"
        ef_tsv = tmpdir / "extra_features.tsv"
        gis_tsv = tmpdir / "gis.tsv"

        # Close idle DB connection before long pure-Python phases.
        connection.close()

        # 1. SHA-256 hashing pass
        sha_digests_ref: dict[str, str] | None = None
        for idx in range(sha_runs):
            total_bytes, digests = _timed(
                phases["sha256_all_tabular"],
                lambda: _sha256_pass(sources.tabular_files),
            )
            if sha_digests_ref is None:
                sha_digests_ref = digests
                counts["sha256_bytes"] = total_bytes
                counts["sha256_digests"] = digests
            elif digests != sha_digests_ref:
                errors.append(f"sha256 mismatch on run {idx + 1}")
            print(
                f"[sha256 {idx + 1}/{sha_runs}] {phases['sha256_all_tabular'].samples[-1]:.2f}s",
                flush=True,
            )

        # 2. Fixtures load
        fixtures_logger = logging.getLogger("counties.harris.etl_pipeline.fixtures_aggregator")
        prev_fixtures_level = fixtures_logger.level
        fixtures_logger.setLevel(logging.WARNING)
        fixtures_agg: FixturesAggregator | None = None
        try:
            for idx in range(runs):
                agg = FixturesAggregator()
                _timed(
                    phases["fixtures_load"], lambda a=agg: a.load_fixtures_file(sources.fixtures)
                )
                stats = agg.get_stats()
                conflict_fields = sum(len(v) for v in agg.conflicting_fields.values())
                fx_summary = {
                    "total_fixture_records": agg.total_fixture_records,
                    "room_records_found": agg.room_records_found,
                    "conflict_buildings": len(agg.conflicting_fields),
                    "conflict_fields": conflict_fields,
                    **stats,
                }
                if idx == 0:
                    counts["fixtures"] = fx_summary
                elif fx_summary != counts["fixtures"]:
                    errors.append(f"fixtures mismatch on run {idx + 1}")
                fixtures_agg = agg
                print(
                    f"[fixtures {idx + 1}/{runs}] {phases['fixtures_load'].samples[-1]:.2f}s",
                    flush=True,
                )
        finally:
            fixtures_logger.setLevel(prev_fixtures_level)
        assert fixtures_agg is not None

        # 3. Parse-only property rows
        for idx in range(runs):
            res = _timed(
                phases["parse_property_only"],
                lambda: _count_rows(iter_property_rows(sources.real_acct)),
            )
            if idx == 0:
                counts["property_parse"] = res
            elif res != counts["property_parse"]:
                errors.append(f"property parse mismatch on run {idx + 1}")
            print(
                f"[parse_prop {idx + 1}/{runs}] {phases['parse_property_only'].samples[-1]:.2f}s",
                flush=True,
            )

        # 4. End-to-end tabular staging into disposable pre-indexed schemas (runs times)
        now_iso = datetime.now(UTC).isoformat()
        account_map_ref: dict[str, int] | None = None
        for idx in range(runs):
            with _disposable_schema() as schema:
                _timed(
                    phases["schema_ddl_preindexed"], lambda s=schema: _create_preindexed_schema(s)
                )

                prop_tsv_stats = _timed(
                    phases["tsv_property_parse_and_format"],
                    lambda i=idx: _write_validated_tsv(
                        PersistenceDataset.PROPERTY,
                        iter_property_rows(sources.real_acct),
                        prop_tsv,
                        timestamp_iso=now_iso,
                        batch_id=f"bench_{i}",
                    ),
                )
                prop_db = _stage_copy_and_insert(schema, PersistenceDataset.PROPERTY, prop_tsv)
                phases["copy_property_temp"].add(float(prop_db["copy_s"]))
                phases["insert_property_indexed"].add(float(prop_db["insert_s"]))
                prop_skipped_conflict = prop_tsv_stats["candidates"] - int(prop_db["loaded"])

                account_map = _timed(
                    phases["load_account_map"], lambda s=schema: _load_account_map(s)
                )
                account_map_ref = account_map

                bldg_tsv_stats = _timed(
                    phases["tsv_building_parse_and_format"],
                    lambda m=account_map, i=idx: _write_validated_tsv(
                        PersistenceDataset.BUILDING,
                        iter_building_rows(sources.building_res, m, fixtures_agg),
                        bldg_tsv,
                        timestamp_iso=now_iso,
                        batch_id=f"bench_{i}",
                    ),
                )
                bldg_db = _stage_copy_and_insert(schema, PersistenceDataset.BUILDING, bldg_tsv)
                phases["copy_building_temp"].add(float(bldg_db["copy_s"]))
                phases["insert_building_indexed"].add(float(bldg_db["insert_s"]))
                bldg_skipped_conflict = bldg_tsv_stats["candidates"] - int(bldg_db["loaded"])

                def _iter_ef(m: dict[str, int]) -> Iterator[RowResult]:
                    ordinals: dict[tuple[str, str, int], int] = {}
                    for ef_path in sources.extra_features:
                        yield from iter_extra_feature_rows(ef_path, m, ordinals=ordinals)

                ef_tsv_stats = _timed(
                    phases["tsv_extra_features_parse_and_format"],
                    lambda m=account_map, i=idx: _write_validated_tsv(
                        PersistenceDataset.EXTRA_FEATURE,
                        _iter_ef(m),
                        ef_tsv,
                        timestamp_iso=now_iso,
                        batch_id=f"bench_{i}",
                    ),
                )
                ef_db = _stage_copy_and_insert(schema, PersistenceDataset.EXTRA_FEATURE, ef_tsv)
                phases["copy_extra_features_temp"].add(float(ef_db["copy_s"]))
                phases["insert_extra_features_indexed"].add(float(ef_db["insert_s"]))
                ef_skipped_conflict = ef_tsv_stats["candidates"] - int(ef_db["loaded"])

                analyze_timings = _analyze_tables(schema)
                phases["analyze_all"].add(sum(analyze_timings.values()))

                # Fresh GIS inspect + apply + readiness refresh on this disposable schema.
                updates, gis_metrics = _gis_inspect_split(sources.parcels_gdb)
                phases["gis_read_file"].add(gis_metrics["read_file_s"])
                phases["gis_centroid_to_crs"].add(gis_metrics["centroid_to_crs_s"])
                phases["gis_python_loop"].add(gis_metrics["python_loop_s"])
                phases["gis_merge_split"].add(gis_metrics["merge_split_s"])
                gis_summary = {
                    k: v
                    for k, v in gis_metrics.items()
                    if k
                    not in {
                        "read_file_s",
                        "centroid_to_crs_s",
                        "python_loop_s",
                        "merge_split_s",
                        "total_s",
                    }
                }
                gis_db = _gis_db_apply_to_bench(schema, updates, gis_tsv)
                phases["gis_tsv_format"].add(float(gis_db["format_s"]))
                phases["gis_db_copy"].add(float(gis_db["copy_s"]))
                phases["gis_db_update"].add(float(gis_db["update_s"]))
                del updates
                ready = _readiness_refresh_bench(schema)
                phases["readiness_refresh"].add(float(ready["seconds"]))

                if idx == 0:
                    counts["gis"] = gis_summary
                    counts["gis_db_updated"] = int(gis_db["updated"])
                    counts["readiness"] = {
                        "cleared": ready["cleared"],
                        "ready": ready["ready"],
                    }
                else:
                    if gis_summary != counts["gis"]:
                        errors.append(f"gis summary mismatch on run {idx + 1}")
                    if int(gis_db["updated"]) != counts["gis_db_updated"]:
                        errors.append(f"gis updated mismatch on run {idx + 1}")
                    if {"cleared": ready["cleared"], "ready": ready["ready"]} != counts[
                        "readiness"
                    ]:
                        errors.append(f"readiness mismatch on run {idx + 1}")

                print(
                    f"[gis {idx + 1}/{runs}] "
                    f"read={gis_metrics['read_file_s']:.2f}s "
                    f"crs={gis_metrics['centroid_to_crs_s']:.2f}s "
                    f"py={gis_metrics['python_loop_s']:.2f}s "
                    f"merge={gis_metrics['merge_split_s']:.2f}s "
                    f"copy={gis_db['copy_s']:.2f}s "
                    f"upd={gis_db['update_s']:.2f}s "
                    f"ready={ready['seconds']:.2f}s",
                    flush=True,
                )

                run_counts = {
                    "property": {
                        **prop_tsv_stats,
                        "loaded": int(prop_db["loaded"]),
                        "conflict_skipped": prop_skipped_conflict,
                    },
                    "building": {
                        **bldg_tsv_stats,
                        "loaded": int(bldg_db["loaded"]),
                        "conflict_skipped": bldg_skipped_conflict,
                    },
                    "extra_features": {
                        **ef_tsv_stats,
                        "loaded": int(ef_db["loaded"]),
                        "conflict_skipped": ef_skipped_conflict,
                    },
                    "account_map_size": len(account_map),
                }
                if idx == 0:
                    counts["staging"] = run_counts
                    counts["analyze_per_table_s"] = analyze_timings
                elif run_counts != counts["staging"]:
                    errors.append(f"staging count mismatch on run {idx + 1}")

                print(
                    f"[stage {idx + 1}/{runs}] "
                    f"prop_tsv={phases['tsv_property_parse_and_format'].samples[-1]:.2f}s "
                    f"prop_copy={prop_db['copy_s']:.2f}s "
                    f"prop_ins={prop_db['insert_s']:.2f}s "
                    f"bldg_tsv={phases['tsv_building_parse_and_format'].samples[-1]:.2f}s "
                    f"bldg_copy={bldg_db['copy_s']:.2f}s "
                    f"bldg_ins={bldg_db['insert_s']:.2f}s "
                    f"ef_tsv={phases['tsv_extra_features_parse_and_format'].samples[-1]:.2f}s "
                    f"ef_copy={ef_db['copy_s']:.2f}s "
                    f"ef_ins={ef_db['insert_s']:.2f}s "
                    f"analyze={sum(analyze_timings.values()):.2f}s",
                    flush=True,
                )

        # 5. Parse-only building and extra_features using real account_map
        connection.close()
        assert account_map_ref is not None
        for idx in range(runs):
            b_res = _timed(
                phases["parse_building_only"],
                lambda: _count_rows(
                    iter_building_rows(sources.building_res, account_map_ref, fixtures_agg)
                ),
            )
            if idx == 0:
                counts["building_parse"] = b_res
            elif b_res != counts["building_parse"]:
                errors.append(f"building parse mismatch on run {idx + 1}")

            def _ef_all() -> Iterator[RowResult]:
                ordinals: dict[tuple[str, str, int], int] = {}
                for ef_path in sources.extra_features:
                    yield from iter_extra_feature_rows(ef_path, account_map_ref, ordinals=ordinals)

            ef_res = _timed(phases["parse_extra_features_only"], lambda: _count_rows(_ef_all()))
            if idx == 0:
                counts["extra_features_parse"] = ef_res
            elif ef_res != counts["extra_features_parse"]:
                errors.append(f"extra_features parse mismatch on run {idx + 1}")
            print(
                f"[parse_child {idx + 1}/{runs}] "
                f"bldg={phases['parse_building_only'].samples[-1]:.2f}s "
                f"ef={phases['parse_extra_features_only'].samples[-1]:.2f}s",
                flush=True,
            )

        # 6. Optional deferred-index comparison: keys only through INSERT, GIS update and
        # readiness refresh, then every deferred index built once per maintenance_work_mem.
        deferred_index_report: dict[str, Any] | None = None
        if run_deferred_index:
            with _disposable_schema() as schema:
                t0 = time.perf_counter()
                deferred = _create_unique_only_schema(schema)
                ddl_s = time.perf_counter() - t0
                heap_loads: dict[str, Any] = {}
                for ds, tsv in (
                    (PersistenceDataset.PROPERTY, prop_tsv),
                    (PersistenceDataset.BUILDING, bldg_tsv),
                    (PersistenceDataset.EXTRA_FEATURE, ef_tsv),
                ):
                    heap_loads[ds.value] = _stage_copy_and_insert(
                        schema, ds, tsv, with_conflict_clause=True
                    )
                _analyze_tables(schema)
                gis_def = _gis_db_copy_update(schema, gis_tsv)
                ready_def = _readiness_refresh_bench(schema)
                if int(gis_def["updated"]) != counts.get("gis_db_updated"):
                    errors.append("deferred gis updated count differs from the indexed run")
                if {"cleared": ready_def["cleared"], "ready": ready_def["ready"]} != counts.get(
                    "readiness"
                ):
                    errors.append("deferred readiness counts differ from the indexed run")
                builds: dict[str, dict[str, Any]] = {}
                with transaction.atomic(), connection.cursor() as cursor:
                    for v_idx, setting in enumerate(maintenance_work_mem):
                        cursor.execute("SET LOCAL maintenance_work_mem = %s", [setting])
                        index_timings: dict[str, dict[str, float]] = {}
                        gin_total = 0.0
                        btree_total = 0.0
                        for table, name, indexdef in deferred:
                            t_i0 = time.perf_counter()
                            cursor.execute(indexdef)
                            elapsed = time.perf_counter() - t_i0
                            index_timings.setdefault(table, {})[name] = round(elapsed, 3)
                            if "USING gin " in indexdef:
                                gin_total += elapsed
                            else:
                                btree_total += elapsed
                        builds[setting] = {
                            "btree_s": round(btree_total, 3),
                            "gin_trgm_s": round(gin_total, 3),
                            "total_s": round(btree_total + gin_total, 3),
                            "per_table_indexes_s": index_timings,
                        }
                        print(
                            f"[deferred_idx mwm={setting}] btree={btree_total:.2f}s "
                            f"gin={gin_total:.2f}s",
                            flush=True,
                        )
                        if v_idx < len(maintenance_work_mem) - 1:
                            for _, name, _ in deferred:
                                cursor.execute(f'DROP INDEX "{schema}"."{name}"')
                analyze_def = _analyze_tables(schema)
                writes_s = (
                    sum(float(load["insert_s"]) for load in heap_loads.values())
                    + float(gis_def["update_s"])
                    + float(ready_def["seconds"])
                )
                indexed_s = sum(
                    phases[name].median
                    for name in (
                        "insert_property_indexed",
                        "insert_building_indexed",
                        "insert_extra_features_indexed",
                        "gis_db_update",
                        "readiness_refresh",
                    )
                )
                deferred_index_report = {
                    "unique_only_ddl_s": round(ddl_s, 3),
                    "deferred_index_count": len(deferred),
                    "loads": {
                        k: {
                            kk: round(vv, 3) if isinstance(vv, float) else vv
                            for kk, vv in v.items()
                        }
                        for k, v in heap_loads.items()
                    },
                    "gis_db_update_s": round(float(gis_def["update_s"]), 3),
                    "readiness_refresh_s": round(float(ready_def["seconds"]), 3),
                    "index_builds_by_maintenance_work_mem": builds,
                    "analyze_s": round(sum(analyze_def.values()), 3),
                    # INSERT + GIS update + readiness, with and without the deferred indexes.
                    "indexed_writes_median_s": round(indexed_s, 3),
                    "deferred_writes_plus_index_build_s": {
                        setting: round(writes_s + build["total_s"], 3)
                        for setting, build in builds.items()
                    },
                }
                print(
                    f"[deferred] inserts+gis+readiness={writes_s:.2f}s "
                    f"(indexed median {indexed_s:.2f}s) "
                    f"gis={gis_def['update_s']:.2f}s ready={ready_def['seconds']:.2f}s",
                    flush=True,
                )

    if gis_runs != runs:
        connection.close()
        # Extra GIS inspect-only runs if caller asked for more than --runs.
        for g_idx in range(max(0, gis_runs - runs)):
            _, gis_metrics = _gis_inspect_split(sources.parcels_gdb)
            phases["gis_read_file"].add(gis_metrics["read_file_s"])
            phases["gis_centroid_to_crs"].add(gis_metrics["centroid_to_crs_s"])
            phases["gis_python_loop"].add(gis_metrics["python_loop_s"])
            phases["gis_merge_split"].add(gis_metrics["merge_split_s"])
            print(
                f"[gis_extra {g_idx + 1}/{gis_runs - runs}] "
                f"read={gis_metrics['read_file_s']:.2f}s "
                f"crs={gis_metrics['centroid_to_crs_s']:.2f}s "
                f"py={gis_metrics['python_loop_s']:.2f}s "
                f"merge={gis_metrics['merge_split_s']:.2f}s",
                flush=True,
            )

    connection.close_if_unusable_or_obsolete()
    after = _public_snapshot()
    if after["counts"] != before["counts"]:
        errors.append(
            f"public row counts changed: before={before['counts']} after={after['counts']}"
        )
    if after["bench_schemas"]:
        errors.append(f"orphan bench schemas remain: {after['bench_schemas']}")

    # Compute Amdahl's Law shares for the end-to-end production staging pipeline
    # (excluding the parse-only micro-phases so nothing is double-counted!).
    amdahl_keys = (
        "sha256_all_tabular",
        "fixtures_load",
        "schema_ddl_preindexed",
        "tsv_property_parse_and_format",
        "copy_property_temp",
        "insert_property_indexed",
        "load_account_map",
        "tsv_building_parse_and_format",
        "copy_building_temp",
        "insert_building_indexed",
        "tsv_extra_features_parse_and_format",
        "copy_extra_features_temp",
        "insert_extra_features_indexed",
        "analyze_all",
        "gis_read_file",
        "gis_centroid_to_crs",
        "gis_python_loop",
        "gis_merge_split",
        "gis_tsv_format",
        "gis_db_copy",
        "gis_db_update",
        "readiness_refresh",
    )
    total_median = sum(phases[k].median for k in amdahl_keys)

    # Derived pure-format delta = tsv_parse_and_format - parse_only
    format_deltas = {
        "property_format_delta_s": round(
            phases["tsv_property_parse_and_format"].median - phases["parse_property_only"].median,
            3,
        ),
        "building_format_delta_s": round(
            phases["tsv_building_parse_and_format"].median - phases["parse_building_only"].median,
            3,
        ),
        "extra_features_format_delta_s": round(
            phases["tsv_extra_features_parse_and_format"].median
            - phases["parse_extra_features_only"].median,
            3,
        ),
    }

    report: dict[str, Any] = {
        "started_at": start_iso,
        "finished_at": datetime.now(UTC).isoformat(),
        "env": {
            "nproc": os.cpu_count(),
            "loadavg": _read_loadavg(),
            "pg": _pg_settings(),
            "libs": _library_versions(),
        },
        "files": {p.name: p.stat().st_size for p in sources.tabular_files},
        "config": {
            "sha_runs": sha_runs,
            "runs": runs,
            "gis_runs": gis_runs,
            "run_deferred_index": run_deferred_index,
            "maintenance_work_mem": list(maintenance_work_mem),
        },
        "total_staging_median_s": round(total_median, 3),
        "phases": {
            name: {
                "category": ps.category,
                "runs": len(ps.samples),
                "median_s": round(ps.median, 3),
                "min_s": round(ps.minimum, 3),
                "max_s": round(ps.maximum, 3),
                "share_pct": (
                    round((ps.median / total_median) * 100.0, 2)
                    if name in amdahl_keys and total_median > 0
                    else None
                ),
                "samples_s": [round(s, 3) for s in ps.samples],
            }
            for name, ps in phases.items()
        },
        "format_deltas_s": format_deltas,
        "counts": counts,
        "deferred_index_comparison": deferred_index_report,
        "safety_check": {"before": before, "after": after},
        "errors": errors,
    }
    return report


def _print_report(report: dict[str, Any]) -> None:
    total = report["total_staging_median_s"]
    print("\n=== Harris ETL Staging Benchmark (Disposable Schema) ===")
    print(f"nproc={report['env']['nproc']}  loadavg={report['env']['loadavg']}")
    print(f"libs={report['env']['libs']}")
    print(f"pg={report['env']['pg']}")
    print(f"total_staging_median_s={total:.3f}  errors={len(report['errors'])}")
    print("\n| Phase | Category | Runs | Median (s) | Min–Max (s) | Share (%) |")
    print("|---|---|---:|---:|---:|---:|")
    for name, data in report["phases"].items():
        share = f"{data['share_pct']:.2f}%" if data["share_pct"] is not None else "micro"
        print(
            f"| `{name}` | {data['category']} | {data['runs']} | "
            f"{data['median_s']:.3f} | {data['min_s']:.3f}–{data['max_s']:.3f} | {share} |"
        )
    print("\nFormat deltas (tsv_parse_and_format - parse_only):", report["format_deltas_s"])
    if report["deferred_index_comparison"] is not None:
        print(
            "\nDeferred index comparison:",
            json.dumps(report["deferred_index_comparison"], indent=2),
        )
    print("\nCounts:", json.dumps(report["counts"], indent=2))
    print("\nSafety check:", json.dumps(report["safety_check"], indent=2))
    if report["errors"]:
        print("\nERRORS:", report["errors"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated Harris ETL staging benchmark")
    parser.add_argument(
        "--extract-dir",
        type=Path,
        default=Path("/app/counties/harris/var/extracted"),
        help="Path to extracted HCAD sources",
    )
    parser.add_argument("--sha-runs", type=int, default=5)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--gis-runs", type=int, default=3)
    parser.add_argument("--no-deferred-index", action="store_true")
    parser.add_argument(
        "--maintenance-work-mem",
        default="64MB",
        help="Comma-separated settings to build the deferred indexes under, e.g. 64MB,1GB",
    )
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    settings = tuple(args.maintenance_work_mem.split(","))
    for setting in settings:
        if not re.fullmatch(r"\d+(kB|MB|GB)", setting):
            parser.error(f"invalid --maintenance-work-mem value: {setting}")
    sources = _resolve_sources(args.extract_dir)
    report = _run_benchmark(
        sources,
        sha_runs=args.sha_runs,
        runs=args.runs,
        gis_runs=args.gis_runs,
        run_deferred_index=not args.no_deferred_index,
        maintenance_work_mem=settings,
    )
    _print_report(report)
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
