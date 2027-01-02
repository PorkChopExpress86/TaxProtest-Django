"""Measure the imports of Harris County.

See docs/guides/MEASURING_IMPORTS.md, "Measuring an import".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from harness import LOAD, MAP, UNPACK, CountyImport, Mark, SourceFile, main

_PROPERTY = "counties.harris.etl_pipeline.orchestrator"
_EXECUTION = f"{_PROPERTY}:_HarrisImportExecution"
_HISTORY = "counties.harris.management.commands.import_assessment_history"
_IMPORTER = "counties.harris.assessment_history:AssessmentHistoryImporter"
_EXEMPTIONS = "counties.harris.management.commands.import_hcad_jur_exempt"


def _environment(options: argparse.Namespace, work: Path) -> dict[str, str]:
    return {
        "HCAD_DOWNLOAD_DIR": str(work / "downloads"),
        "HCAD_EXTRACT_DIR": str(work / "extracted"),
        "HCAD_LOG_DIR": str(work / "logs"),
    }


def _property_environment(options: argparse.Namespace, work: Path) -> dict[str, str]:
    # The command has no option for the year.
    return {**_environment(options, work), "ETL_DATA_YEAR": str(options.year)}


def _one_year(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--year", type=int, required=True)


def _years(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start-year", type=int, required=True)
    parser.add_argument("--end-year", type=int, required=True)


def _exemption_arguments(parser: argparse.ArgumentParser) -> None:
    _one_year(parser)
    parser.add_argument(
        "--all-accounts",
        action="store_true",
        help="Load every account. Without it the import loads those of published homes, so it "
        "needs --start-from with a database that a property import filled.",
    )


def _history_files(options: argparse.Namespace) -> list[SourceFile]:
    """The zips of each year's folder. Without a hearing zip a year loads its certified values."""
    return [
        SourceFile(f"{year}/{name}", f"assessment_history/{year}/{name}", required)
        for year in range(options.start_year, options.end_year + 1)
        for name, required in (("Real_acct_owner.zip", True), ("Hearing_files.zip", False))
    ]


IMPORTS = {
    "property": CountyImport(
        county="harris",
        help="import_all_data, from Real_acct_owner.zip, Real_building_land.zip and Parcels.zip",
        add_arguments=_one_year,
        files=lambda options: [
            SourceFile(name, name)
            for name in ("Real_acct_owner.zip", "Real_building_land.zip", "Parcels.zip")
        ],
        command=lambda options: ["import_all_data", "--skip-download"],
        environment=_property_environment,
        marks=(
            Mark("Copy the zips", (f"{_PROPERTY}:working_source_root",), UNPACK),
            Mark("Unpack", (f"{_EXECUTION}._execute_extract",), UNPACK),
            Mark(
                "Check the files",
                ("counties.harris.etl_pipeline.source_validation:validate_harris_sources",),
            ),
            Mark(
                "Read the parcel layer",
                ("counties.harris.etl_pipeline.gis_loader:read_parcel_layer",),
                MAP,
            ),
            # Parts of it: the copy is made once, in the first reading.
            Mark("Copy the parcel layer", ("counties.common.map_layers:copy_layer",), MAP),
            Mark("Read the layer's file", ("geopandas:read_file",), MAP),
            Mark("Load the files", (f"{_EXECUTION}._execute_transform_load",), LOAD),
            Mark("Refresh readiness", (f"{_EXECUTION}._refresh_readiness_once",)),
            Mark("Build the indexes", ("counties.common.candidate_staging:DeferredIndexes.build",)),
            Mark("Publish", ("counties.common.candidate_lifecycle:publish",)),
        ),
        load_ends_with_last_write=True,
        database_ratio=1.5,
    ),
    "history": CountyImport(
        county="harris",
        help="import_assessment_history, from <year>/Real_acct_owner.zip and "
        "<year>/Hearing_files.zip of each year",
        add_arguments=_years,
        files=_history_files,
        command=lambda options: [
            "import_assessment_history",
            "--skip-download",
            f"--start-year={options.start_year}",
            f"--end-year={options.end_year}",
        ],
        environment=_environment,
        marks=(
            Mark("Copy the zips", (f"{_HISTORY}:working_source_root",), UNPACK),
            Mark(
                "Unpack",
                ("counties.harris.etl_pipeline.extract:ExtractManager.extract_batch",),
                UNPACK,
            ),
            # It deletes the old rows first, so it reads the files within the load.
            Mark("Read and store", (f"{_IMPORTER}.replace_year",), LOAD, lambda _, year, *__: year),
            Mark("Remove the unpacked files", (f"{_HISTORY}:Command._remove_unpacked",), UNPACK),
        ),
        load_ends_with_last_write=False,
        database_ratio=1.0,
    ),
    "exemptions": CountyImport(
        county="harris",
        help="import_hcad_jur_exempt, from Real_jur_exempt.zip",
        add_arguments=_exemption_arguments,
        files=lambda options: [SourceFile("Real_jur_exempt.zip", "Real_jur_exempt.zip")],
        command=lambda options: [
            "import_hcad_jur_exempt",
            f"--tax-year={options.year}",
            *(["--all-accounts"] if options.all_accounts else []),
        ],
        environment=_environment,
        marks=(
            Mark("Unpack", (f"{_EXEMPTIONS}:Command._extract",), UNPACK),
            Mark("Read the rates", (f"{_EXEMPTIONS}:Command._load_rates",)),
            Mark("Read and stage the rows", (f"{_EXEMPTIONS}:Command._copy_into_stage",), LOAD),
            Mark("Verify the stored rows", (f"{_EXEMPTIONS}:Command._verify_applied",)),
        ),
        load_ends_with_last_write=True,
        database_ratio=12.0,
    ),
}

if __name__ == "__main__":
    sys.exit(main(IMPORTS))
