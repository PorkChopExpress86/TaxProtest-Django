"""County-owned inspection of the exact selected Harris property inputs."""

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import hcad_fast

from counties.common.import_audit import record_sources
from counties.common.import_source_selection import recorded_as
from counties.common.import_writers import ReusedSource, reused_source
from counties.common.models import ImportOperation
from counties.harris.models import PropertyRecord
from counties.harris.source_catalog import DataSource, DataSourceType, HcadSourceId

from .candidate import loaded_records
from .config import ETLConfig
from .extract import ZIP_READ_ERRORS, ExtractManager
from .gis_loader import gis_layer_files, inspect_gis_parcels, select_preferred_gis_shapefile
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
        # These supply facts for building_res rather than persisted rows.
        facts = (HcadDataset.ROOM_COUNTS, HcadDataset.CONDITION)
        counted = [item for item in self.files if item["schema"] not in facts]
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
                    if ExtractManager.member_digest(contents, name) == expected[str(path)]:
                        matched = True
                if not matched:
                    result.errors.append(
                        f"{path.name}: extracted content does not match the retained archive"
                    )
    except ZIP_READ_ERRORS as exc:
        result.errors.append(f"{archive.name}: extracted-source attribution unavailable: {exc}")


def _recorded_download(
    source: DataSource, archive: Path, reused: ReusedSource | None
) -> dict[str, Any]:
    """Return what the import that downloaded ``archive`` recorded about it, or nothing.

    An import records only the downloads of its own scope, so the record can be several imports
    back: each copy the archive came through must still be the version in use.
    """
    while reused is not None and reused.supplied(archive):
        evidence = reused.prior.evidence
        acquired = evidence.get("acquired_sources", {}).get(source.filename, {})
        # A recovery stores an entry without either for a file that no import had recorded.
        if acquired.get("source_url") or acquired.get("source_year"):
            return acquired
        reused_from = evidence.get("reused_from", {})
        earlier = reused_from.get(recorded_as(reused.base_root, reused_from))
        if earlier is None:
            break
        reused = reused._replace(prior=ImportOperation.objects.get(pk=earlier))
    return {}


def _unrecorded_year_warning(source: DataSource, year: int) -> str:
    warning = (
        f"{source.name}: the year of this file is not recorded, so it is taken as {year} without "
        f"a check. To use HCAD's file for {year}, run an import that downloads it, without "
        "--skip-download or --skip-extract."
    )
    if source.source_type is DataSourceType.GIS_DATA:
        warning += (
            f" If HCAD has not posted its {year} parcels yet, that loads its current file, whose "
            "year is not confirmed either."
        )
    return warning


def validate_harris_sources(
    config: ETLConfig,
    sources: list[DataSource],
    year: int,
    operation: ImportOperation,
    *,
    reading: HcadSourceReading,
) -> HarrisSourceValidation:
    """Validate the import's sources; ``reading`` is the import's HCAD source reading.

    Each source must be of ``year``, or in a recovery of the year its files were imported as.
    """
    result = HarrisSourceValidation()
    manager = ExtractManager(config)
    gis_layers: list[tuple[Path, int]] = []
    unconfirmed_years: set[Path] = set()
    multi_fixtures_sources: list[tuple[DataSource, tuple[Path, ...]]] = []
    reused = reused_source(operation, config.download_dir)
    expected_years = {source.source_id: year for source in sources}
    recovery = operation.evidence.get("recovery")
    if recovery:
        for source in sources:
            records = loaded_records(recovery["sources"], recovery["source_operation_id"], source)
            expected_years[source.source_id] = records[0]["requested_year"]
    for source in sources:
        expected_year = expected_years[source.source_id]
        root = manager.get_extract_path(source)
        archive = manager.get_archive_path(source)
        acquired = operation.evidence.get("acquired_sources", {}).get(
            source.filename
        ) or _recorded_download(source, archive, reused)
        if acquired:
            operation.evidence.setdefault("acquired_sources", {})[source.filename] = acquired
            if acquired.get("source_year") is not None and acquired["source_year"] != expected_year:
                result.errors.append(
                    f"{source.name}: acquired source year {acquired['source_year']} differs from "
                    f"requested {expected_year}"
                )
        # The rows of the property file carry its year; no other file's rows do.
        # A recovery replays recorded files, so its operator has no other file to choose.
        elif (
            source.source_id is not HcadSourceId.REAL_ACCOUNT_OWNER
            and not recovery
            and (archive.exists() or root.exists())
        ):
            operation.warnings.append(_unrecorded_year_warning(source, year))
        record_sources(
            operation,
            [archive],
            source_id=source.source_id.value,
            requested_year=expected_year,
            source_year=acquired.get("source_year"),
            source_url=acquired.get("source_url"),
        )
        if archive.exists():
            try:
                with zipfile.ZipFile(archive) as contents:
                    if contents.testzip() is not None:
                        result.errors.append(f"{archive.name}: corrupt archive content")
            except ZIP_READ_ERRORS as exc:
                result.errors.append(f"{archive.name}: archive integrity unavailable: {exc}")
        if source.source_type == DataSourceType.GIS_DATA:
            layer = select_preferred_gis_shapefile(root)
            if layer is None:
                result.errors.append(f"{source.name}: no requested GIS layer")
            else:
                gis_layers.append((layer, expected_year))
                paths = gis_layer_files(layer)
                record_sources(
                    operation,
                    paths,
                    source_id=source.source_id.value,
                    requested_year=expected_year,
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
        if len(source_reading.files(HcadDataset.CONDITION)) > 1:
            result.errors.append(f"{source.name}: more than one structural_elem1 file")
        for member in source_reading.members:
            path = member.path
            record_sources(
                operation,
                [path],
                source_id=source.source_id.value,
                requested_year=expected_year,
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
    condition_files: list[dict[str, Any]] = []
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
                # Either file can be the unreadable one; the error names the file of conditions.
                name = f"{source_reading.source.name}: {fixtures_files[0].name}"
                result.errors.append(f"{name} not loaded: {exc}")
                fixtures_by_source[source_id] = hcad_fast.FixturesTable.empty()
            else:
                fixtures_by_source[source_id] = table
                fixtures_results.append((fixtures_files[0], table))
                if table.condition_counts is not None:
                    condition_files.append(
                        {
                            "path": str(source_reading.files(HcadDataset.CONDITION)[-1]),
                            "schema": HcadDataset.CONDITION.value,
                            **table.condition_counts,
                            "observed_source_years": [],
                        }
                    )

    rust_account_map: hcad_fast.AccountMap | None = None
    if not reading.files(HcadDataset.PROPERTY):
        result.account_map = dict(
            PropertyRecord.objects.filter(is_residential=True).values_list("account_number", "pk")
        )
        rust_account_map = hcad_fast.AccountMap.from_dict(result.account_map)

    for dataset, source_id in (
        (HcadDataset.PROPERTY, HcadSourceId.REAL_ACCOUNT_OWNER),
        (HcadDataset.BUILDING, HcadSourceId.REAL_BUILDING_LAND),
        (HcadDataset.EXTRA_FEATURE, HcadSourceId.REAL_BUILDING_LAND),
    ):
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
                expected_year=expected_years.get(source_id, year),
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
                "loaded": table.records_used,
                "invalid": table.invalid,
                "skipped": table.skipped,
                "observed_source_years": [],
            }
        )
        if table.missing_required_columns:
            result.errors.append(f"{path.name}: invalid layout; missing required columns")
        rows = table.total_fixture_records - table.blank
        if rows and table.misaligned == rows:
            result.errors.append(f"{path.name}: no row matches the header layout")
        _append_problems(result, path.name, table.problems)
    # Nothing in this optional file stops an import: what it does not tell is unknown.
    result.files.extend(condition_files)

    for path, expected_year in gis_layers:
        try:
            inspection = inspect_gis_parcels(str(path), expected_source_year=expected_year)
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
