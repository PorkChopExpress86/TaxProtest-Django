"""Measure the imports of Brazos County.

See docs/guides/MEASURING_IMPORTS.md, "Measuring an import".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from harness import LOAD, MAP, UNPACK, CountyImport, Mark, SourceFile, main

_HISTORY = "counties.brazos.management.commands.import_brazos_assessment_history"


def _environment(options: argparse.Namespace, work: Path) -> dict[str, str]:
    return {
        "BCAD_DOWNLOAD_DIR": str(work / "downloads"),
        "BCAD_EXTRACT_DIR": str(work / "extracted"),
        "BCAD_LOG_DIR": str(work / "logs"),
    }


def _one_year(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--year", type=int, required=True)


def _years(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start-year", type=int, required=True)
    parser.add_argument("--end-year", type=int, required=True)


def _archives(*names: str) -> list[SourceFile]:
    return [SourceFile(name, name) for name in names]


IMPORTS = {
    "property": CountyImport(
        county="brazos",
        help="refresh_brazos_annual, from bcad_certified_<year>.zip and bcad_gis_<year>.zip",
        add_arguments=_one_year,
        files=lambda options: _archives(
            f"bcad_certified_{options.year}.zip", f"bcad_gis_{options.year}.zip"
        ),
        command=lambda options: [
            "refresh_brazos_annual",
            "--skip-download",
            f"--year={options.year}",
        ],
        environment=_environment,
        marks=(
            Mark(
                "Copy the certified zip",
                ("counties.brazos.cad_refresh:working_source_root",),
                UNPACK,
            ),
            Mark(
                "Copy the parcel zip", ("counties.brazos.gis_refresh:working_source_root",), UNPACK
            ),
            Mark(
                "Unpack the certified roll",
                ("counties.brazos.cad_refresh:CadRefreshStage._extract",),
                UNPACK,
            ),
            Mark(
                "Unpack the parcel layer",
                ("counties.brazos.gis_refresh:GisRefreshStage._extract",),
                UNPACK,
            ),
            Mark(
                "Check the certified roll", ("counties.brazos.cad_refresh:CadRefreshStage.inspect",)
            ),
            Mark(
                "Check the parcel layer", ("counties.brazos.gis_refresh:GisRefreshStage.inspect",)
            ),
            Mark("Read the parcel layer", ("counties.brazos.gis_refresh:read_parcel_layer",), MAP),
            # Parts of it: the copy is made once, in the first reading.
            Mark("Copy the parcel layer", ("counties.common.map_layers:copy_layer",), MAP),
            Mark("Read the layer's file", ("geopandas:read_file",), MAP),
            Mark(
                "Load the certified roll",
                ("counties.brazos.cad_refresh:CadRefreshStage.persist",),
                LOAD,
            ),
            Mark(
                "Load the parcel layer",
                ("counties.brazos.gis_refresh:GisRefreshStage.persist",),
                LOAD,
            ),
            # Nothing to carry unless the import starts from published homes (--start-from).
            Mark("Carry the positions", ("counties.brazos.property_import:carry_positions",)),
            Mark("Build the indexes", ("counties.common.candidate_staging:DeferredIndexes.build",)),
            Mark("Publish", ("counties.common.candidate_lifecycle:publish",)),
        ),
        load_ends_with_last_write=True,
        database_ratio=1.5,
    ),
    "history": CountyImport(
        county="brazos",
        help="import_brazos_assessment_history, from bcad_certified_<year>.zip of each year",
        add_arguments=_years,
        files=lambda options: _archives(
            *(
                f"bcad_certified_{year}.zip"
                for year in range(options.start_year, options.end_year + 1)
            )
        ),
        command=lambda options: [
            "import_brazos_assessment_history",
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
        database_ratio=0.5,
        # An older command loads only published homes without it, and an empty database has none.
        options_if_known=("--all-accounts",),
    ),
}

if __name__ == "__main__":
    sys.exit(main(IMPORTS))
