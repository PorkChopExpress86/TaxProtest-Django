"""Measure the imports of Brazoria County.

See docs/guides/MEASURING_IMPORTS.md, "Measuring an import".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from harness import LOAD, MAP, UNPACK, CountyImport, Mark, SourceFile, main

_HISTORY = "counties.brazoria.management.commands.import_brazoria_assessment_history"


def _environment(options: argparse.Namespace, work: Path) -> dict[str, str]:
    return {
        "BRAZORIA_DOWNLOAD_DIR": str(work / "downloads"),
        "BRAZORIA_EXTRACT_DIR": str(work / "extracted"),
        "BRAZORIA_LOG_DIR": str(work / "logs"),
    }


def _one_year(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--year", type=int, required=True)


def _years(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start-year", type=int, required=True)
    parser.add_argument("--end-year", type=int, required=True)


def _archives(*names: str) -> list[SourceFile]:
    """Each zip, with the file beside it that says where BCAD offered it and since when."""
    return [
        file
        for name in names
        for file in (
            SourceFile(name, name),
            SourceFile(f"{name}.source.json", f"{name}.source.json", required=False),
        )
    ]


IMPORTS = {
    "property": CountyImport(
        county="brazoria",
        help="refresh_brazoria_annual, from brazoria_certified_<year>.zip and "
        "brazoria_parcels_w_owner.zip",
        add_arguments=_one_year,
        files=lambda options: _archives(
            f"brazoria_certified_{options.year}.zip", "brazoria_parcels_w_owner.zip"
        ),
        command=lambda options: [
            "refresh_brazoria_annual",
            "--skip-download",
            f"--year={options.year}",
        ],
        environment=_environment,
        marks=(
            Mark(
                "Copy the certified zip",
                ("counties.brazoria.cad_refresh:working_source_root",),
                UNPACK,
            ),
            Mark(
                "Copy the parcel zip",
                ("counties.brazoria.parcel_layer:working_source_root",),
                UNPACK,
            ),
            Mark(
                "Unpack the certified roll",
                ("counties.brazoria.cad_refresh:CadRefreshStage._extract",),
                UNPACK,
            ),
            Mark(
                "Unpack the parcel layer",
                ("counties.brazoria.parcel_layer:ParcelLayerStage._extract",),
                UNPACK,
            ),
            Mark(
                "Check the certified roll",
                ("counties.brazoria.cad_refresh:CadRefreshStage.inspect",),
            ),
            Mark(
                "Check the parcel layer",
                ("counties.brazoria.parcel_layer:ParcelLayerStage.inspect",),
            ),
            Mark(
                "Read the parcel layer", ("counties.brazoria.parcel_layer:read_parcel_layer",), MAP
            ),
            # Parts of it: the copy is made once, in the first reading.
            Mark("Copy the parcel layer", ("counties.common.map_layers:copy_layer",), MAP),
            Mark("Read the layer's file", ("geopandas:read_file",), MAP),
            Mark(
                "Load the certified roll",
                ("counties.brazoria.cad_refresh:CadRefreshStage.persist",),
                LOAD,
            ),
            Mark(
                "Load the parcel layer",
                ("counties.brazoria.parcel_layer:ParcelLayerStage.persist",),
                LOAD,
            ),
            Mark("Build the indexes", ("counties.common.candidate_staging:DeferredIndexes.build",)),
            Mark("Publish", ("counties.common.candidate_lifecycle:publish",)),
        ),
        load_ends_with_last_write=True,
        database_ratio=1.0,
    ),
    "history": CountyImport(
        county="brazoria",
        help="import_brazoria_assessment_history, from brazoria_certified_<year>.zip of each year",
        add_arguments=_years,
        files=lambda options: _archives(
            *(
                f"brazoria_certified_{year}.zip"
                for year in range(options.start_year, options.end_year + 1)
            )
        ),
        command=lambda options: [
            "import_brazoria_assessment_history",
            "--skip-download",
            f"--start-year={options.start_year}",
            f"--end-year={options.end_year}",
        ],
        environment=_environment,
        marks=(
            Mark("Copy the zips", (f"{_HISTORY}:working_source_root",), UNPACK),
            Mark(
                "Unpack", (f"{_HISTORY}:extract_zip",), UNPACK, lambda _, folder, **__: folder.name
            ),
            Mark(
                "Read and check", (f"{_HISTORY}:examine",), None, lambda _, year, *__, **___: year
            ),
            Mark("Store", (f"{_HISTORY}:settle",), LOAD, lambda _, answer, **__: answer.tax_year),
            Mark("Remove the unpacked files", (f"{_HISTORY}:Command._remove_extraction",), UNPACK),
        ),
        load_ends_with_last_write=False,
        database_ratio=0.25,
        # An older command loads only published homes without it, and an empty database has none.
        options_if_known=("--all-accounts",),
    ),
}

if __name__ == "__main__":
    sys.exit(main(IMPORTS))
