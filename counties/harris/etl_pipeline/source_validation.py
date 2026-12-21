"""County-owned inspection of the exact selected Harris property inputs."""

import hashlib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import hcad_fast

from counties.common.import_audit import record_sources
from counties.common.import_source_digests import is_source_file
from counties.common.import_writers import reused_source
from counties.common.models import ImportOperation
from counties.harris.models import PropertyRecord
from counties.harris.source_catalog import DataSource, DataSourceType

from .config import ETLConfig
from .extract import ExtractManager
from .gis_loader import inspect_gis_parcels, select_preferred_gis_shapefile
from .source_reading import HcadDataset, HcadSourceReading

_MAX_ERRORS = 50


@dataclass
class HarrisSourceValidation:
    errors: list[str] = field(default_factory=list)
    # Populated only on the DB-fallback branch when real_acct is absent; when real_acct is
    # validated through hcad_fast, the map stays inside rust_account_map to avoid eagerly
    # materializing ~1.17M Python dict entries.
    account_map: dict[str, int] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)

    def evidence(self) -> dict[str, Any]:
        return {
            "valid": not self.errors,
            "errors": self.errors,
            "files": self.files,
            "database_publication": "Database publication untested",
        }

    def metrics(self) -> dict[str, Any]:
        # Fixtures supply room counts for building_res rather than persisted rows.
        counted = [item for item in self.files if item["schema"] != "fixtures"]
        return {
            "records_loaded": sum(item["loaded"] for item in counted if item["schema"] != "gis"),
            "records_invalid": sum(item["invalid"] for item in counted),
            "records_skipped": sum(item["skipped"] for item in counted),
            "records_failed": 0,
            "gis_coordinates_updated": sum(
                item["loaded"] for item in counted if item["schema"] == "gis"
            ),
            "_sources_succeeded": 1 if not self.errors else 0,
            "_wrote_data": False,
        }


def _append_problems(
    result: HarrisSourceValidation,
    file_name: str,
    problems: list[tuple[int, str, str]],
) -> None:
    by_line: dict[int, list[str]] = {}
    for line, _field, reason in problems:
        by_line.setdefault(line, []).append(reason)
    for line, reasons in by_line.items():
        if len(result.errors) >= _MAX_ERRORS:
            break
        result.errors.append(f"{file_name}:{line}: {'; '.join(reasons)}")


def _check_archive_inputs(
    archive: Path,
    paths: list[Path],
    operation: ImportOperation,
    result: HarrisSourceValidation,
    *,
    relative_to: Path | None = None,
) -> None:
    if not archive.exists():
        return
    expected = {
        source["path"]: source["sha256"] for source in operation.evidence.get("sources", [])
    }
    try:
        with zipfile.ZipFile(archive) as contents:
            for path in paths:
                if not path.is_file():
                    continue
                suffix = (
                    str(path.relative_to(relative_to) if relative_to else path.name)
                    .replace("\\", "/")
                    .lower()
                )
                members = [
                    name
                    for name in contents.namelist()
                    if name.replace("\\", "/").lower() == suffix
                    or name.replace("\\", "/").lower().endswith("/" + suffix)
                ]
                matched = False
                for name in members:
                    digest = hashlib.sha256()
                    with contents.open(name) as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest() == expected[str(path)]:
                        matched = True
                if not matched:
                    result.errors.append(
                        f"{path.name}: extracted content does not match the retained archive"
                    )
    except (OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        result.errors.append(f"{archive.name}: extracted-source attribution unavailable: {exc}")


def validate_harris_sources(
    config: ETLConfig,
    sources: list[DataSource],
    year: int,
    operation: ImportOperation,
    *,
    reading: HcadSourceReading,
) -> HarrisSourceValidation:
    """Validate the import's sources; ``reading`` is the import's HCAD source reading."""
    result = HarrisSourceValidation()
    manager = ExtractManager(config)
    gis_paths = []
    unconfirmed_years: set[Path] = set()
    multi_fixtures_sources: list[tuple[DataSource, tuple[Path, ...]]] = []
    for source in sources:
        root = manager.get_extract_path(source)
        archive = manager.get_archive_path(source)
        acquired = operation.evidence.get("acquired_sources", {}).get(source.filename, {})
        reused = None if acquired else reused_source(operation, config.download_dir)
        if reused is not None:
            acquired = reused.prior.evidence.get("acquired_sources", {}).get(source.filename, {})
        if acquired:
            operation.evidence.setdefault("acquired_sources", {})[source.filename] = acquired
            if acquired.get("source_year") is not None and acquired["source_year"] != year:
                result.errors.append(
                    f"{source.name}: acquired source year {acquired['source_year']} differs from requested {year}"
                )
        record_sources(
            operation,
            [archive],
            source_id=source.source_id.value,
            requested_year=year,
            source_year=acquired.get("source_year"),
            source_url=acquired.get("source_url"),
        )
        if archive.exists():
            try:
                with zipfile.ZipFile(archive) as contents:
                    if contents.testzip() is not None:
                        result.errors.append(f"{archive.name}: corrupt archive content")
            except (OSError, zipfile.BadZipFile, NotImplementedError) as exc:
                result.errors.append(f"{archive.name}: archive integrity unavailable: {exc}")
        if source.source_type == DataSourceType.GIS_DATA:
            layer = select_preferred_gis_shapefile(root)
            if layer is None:
                result.errors.append(f"{source.name}: no requested GIS layer")
            else:
                gis_paths.append(layer)
                paths = sorted(
                    path
                    for path in (
                        layer.rglob("*") if layer.is_dir() else layer.parent.glob(f"{layer.stem}.*")
                    )
                    if is_source_file(path)
                )
                record_sources(
                    operation,
                    paths,
                    source_id=source.source_id.value,
                    requested_year=year,
                    source_year=acquired.get("source_year"),
                )
                # The parcel layer carries no tax year; a yearless download cannot be dated.
                if source.fallback_url and acquired.get("source_url") == source.fallback_url:
                    unconfirmed_years.add(layer)
                _check_archive_inputs(archive, paths, operation, result, relative_to=layer.parent)
            continue
        source_reading = reading.source_reading(source)
        missing = source_reading.missing_required_members
        if missing:
            result.errors.append(f"{source.name}: required files missing: {', '.join(missing)}")
        fixtures_files = source_reading.files(HcadDataset.ROOM_COUNTS)
        if len(fixtures_files) > 1:
            result.errors.append(f"{source.name}: more than one fixtures file")
            multi_fixtures_sources.append((source, fixtures_files))
        for member in source_reading.members:
            path = member.path
            record_sources(
                operation,
                [path],
                source_id=source.source_id.value,
                requested_year=year,
                source_year=None,
            )
            _check_archive_inputs(archive, [path], operation, result)

    # Always run the Rust pass on readable sources so even failed imports record counts.
    # Read each source's fixtures once; single-file sources reuse source_reading.room_counts()
    # so the load shares the same FixturesTable, while multi-fixtures sources load each file
    # once for its counts and pass an empty table to building_res validation.
    multi_source_ids = {source.source_id for source, _ in multi_fixtures_sources}
    fixtures_by_source: dict[Any, hcad_fast.FixturesTable] = {}
    fixtures_results: list[tuple[Path, hcad_fast.FixturesTable]] = []
    for source_reading in reading.sources:
        fixtures_files = source_reading.files(HcadDataset.ROOM_COUNTS)
        source_id = source_reading.source.source_id
        if not fixtures_files:
            fixtures_by_source[source_id] = hcad_fast.FixturesTable.empty()
        elif source_id in multi_source_ids:
            fixtures_by_source[source_id] = hcad_fast.FixturesTable.empty()
            for path in fixtures_files:
                try:
                    fixtures_results.append((path, hcad_fast.load_fixtures_file(str(path))))
                except OSError as exc:
                    result.errors.append(f"{path.name}: unreadable source: {exc}")
        else:
            try:
                table = source_reading.room_counts().table
            except OSError as exc:
                result.errors.append(f"{fixtures_files[0].name}: unreadable source: {exc}")
                fixtures_by_source[source_id] = hcad_fast.FixturesTable.empty()
            else:
                fixtures_by_source[source_id] = table
                fixtures_results.append((fixtures_files[0], table))

    rust_account_map: hcad_fast.AccountMap | None = None
    if not reading.files(HcadDataset.PROPERTY):
        result.account_map = dict(
            PropertyRecord.objects.filter(is_residential=True).values_list("account_number", "pk")
        )
        rust_account_map = hcad_fast.AccountMap.from_dict(result.account_map)

    for dataset in (HcadDataset.PROPERTY, HcadDataset.BUILDING, HcadDataset.EXTRA_FEATURE):
        schema = dataset.value
        dataset_paths = [str(path) for path in reading.files(dataset)]
        fixtures_tables = (
            [
                fixtures_by_source[source_reading.source.source_id]
                for source_reading in reading.sources
                for _ in source_reading.files(dataset)
            ]
            if dataset is HcadDataset.BUILDING
            else None
        )
        if dataset is not HcadDataset.PROPERTY and rust_account_map is None:
            continue
        try:
            summary = hcad_fast.validate_dataset(
                schema,
                dataset_paths,
                account_map=None if dataset is HcadDataset.PROPERTY else rust_account_map,
                fixtures=fixtures_tables,
                expected_year=year,
            )
        except OSError as exc:
            result.errors.append(f"{schema}: unreadable source: {exc}")
            continue
        for file_result in summary.files:
            path = Path(file_result.path)
            result.files.append(
                {
                    "path": file_result.path,
                    "schema": schema,
                    "records": file_result.records,
                    "loaded": file_result.loaded,
                    "invalid": file_result.invalid,
                    "skipped": file_result.skipped,
                    "observed_source_years": list(file_result.observed_source_years),
                }
            )
            _append_problems(result, path.name, file_result.problems)
            non_blank = file_result.records - file_result.blank
            if non_blank == 0 and schema in ("real_acct", "building_res"):
                result.errors.append(f"{path.name}: required source contains no records")
            elif non_blank and file_result.misaligned == non_blank:
                result.errors.append(f"{path.name}: no row matches the header layout")
        for file_name, identity in summary.conflicts:
            result.errors.append(f"{file_name}: conflicting canonical {schema} identity {identity}")
        if dataset is HcadDataset.PROPERTY and dataset_paths and summary.account_map is not None:
            # Keep the map in Rust; result.account_map intentionally stays empty here.
            # With no property files the map stays the published one built above.
            rust_account_map = summary.account_map

    for path, table in fixtures_results:
        result.files.append(
            {
                "path": str(path),
                "schema": "fixtures",
                "records": table.total_fixture_records,
                "loaded": table.room_records_found,
                "invalid": table.invalid,
                "skipped": table.skipped,
                "observed_source_years": [],
            }
        )
        if table.missing_required_columns:
            result.errors.append(f"{path.name}: invalid layout; missing required columns")
        _append_problems(result, path.name, table.problems)

    for path in gis_paths:
        try:
            inspection = inspect_gis_parcels(str(path), expected_source_year=year)
            coordinates = inspection.coordinates
            gis_file: dict[str, Any] = {
                "path": str(path),
                "schema": "gis",
                "records": len(coordinates) + inspection.invalid + inspection.skipped,
                "loaded": len(coordinates),
                "invalid": inspection.invalid,
                "skipped": inspection.skipped,
                "observed_source_years": list(inspection.source_years),
            }
            # Present only when parcels were merged, so evidence without merges keeps
            # its ADR-0024 pinned bytes.
            if inspection.merged_accounts:
                gis_file["merged_accounts"] = list(inspection.merged_accounts)
            if path in unconfirmed_years:
                gis_file["source_year_unconfirmed"] = True
            result.files.append(gis_file)
            if not coordinates:
                result.errors.append(f"{path.name}: requested GIS has no usable coordinates")
        except Exception as exc:
            result.errors.append(f"{path.name}: unusable requested GIS: {exc}")
    operation.evidence["validation"] = result.evidence()
    return result
