"""GIS source stage for a Brazos annual property refresh.

Unlike Harris's load_gis_data (lat/long only), this shapefile is the source of
several PropertyAccount fields: coordinates, state_class, living_area,
year_built, and class_code. The certified export has state codes too, in
APPRAISAL_INFO.TXT (see INFO_LAYOUT in parsers/pacs.py), but they are not
loaded; state_class is this shapefile's. See
docs/research/brazos-gis-parcel-shapefile.md (wayfinder tickets #4-#7) for the
full field survey this command implements.

NOT sourced from here: total_value/land_value/improvement_value/
assessed_value. The shapefile's "<year> Certified Shapefiles Download" link
turns out to be a rolling current/preliminary snapshot, not a frozen
certified-year archive -- confirmed against BCAD's own live property search
(esearch.brazoscad.org) for a real property, where the shapefile's value
matched the *next* tax year's page, not the target year's, even though
living_area/year_built/class_code/situs happened to match (those are
structurally stable fields, which is why the mismatch was easy to miss until
checked against dollar values specifically). assessed_value is instead
rolled up in load_brazos_cad.py from APPRAISAL_ENTITY_INFO.TXT, which is
genuinely tax_year-accurate. total_value/land_value/improvement_value and the
two cap amounts are the certified ones load_brazos_cad reads from
APPRAISAL_INFO.TXT (see docs/research/brazos-values.md). This stage must not
write any of them.

Nor are situs_city/situs_zip, which load_brazos_cad reads from APPRAISAL_INFO.TXT.
The shapefile's addr_city, addr_state and addr_zip are the owner's mailing address.
This stage must not write situs_city or situs_zip.

situs_address comes from APPRAISAL_INFO.TXT too, and this stage fills it only where
that file has none (#337). An address stored before this stage runs is the export's:
the property import runs it only on rows that the certified CAD stage loaded and that
no GIS stage has written to since.

This stage UPDATES existing PropertyAccount rows (in one statement, joined
on prop_id + tax_year) rather than the delete-then-recreate pattern
load_brazos_cad uses for the fixed-width files -- PropertyAccount rows must
already exist (from load_brazos_cad) before this command has anything to
join against. The production entry point is ``refresh_brazos_annual``, which
coordinates this enrichment after the CAD rebuild in one transaction. This
low-level command is a targeted recovery adapter and must be run after any
direct use of ``load_brazos_cad`` for the same year, because its
APPRAISAL_INFO.TXT step fully recreates PropertyAccount rows.

Pipeline:
  1. Scrape https://brazoscad.org/tax-information/gis/ for the
     "... Certified Shapefiles Download" .zip link of the year that the
     caller named, or else of the newest year (the page also lists
     a monthly-update variant and unrelated map-book downloads, so
     link text -- not just file extension -- must be checked).
     Stop when that year has more than one, or none.
  2. Stream-download the archive into BCAD_DOWNLOAD_DIR. Without --force, a
     zip already there is used instead, with a warning unless BCAD's file is
     known to have the same size.
  3. Extract to BCAD_EXTRACT_DIR/gis/ and locate the .shp file.
  4. Read via geopandas, choose a point inside each parcel (its centre, or
     another point when the centre is outside), and reproject the points from
     EPSG:2277 (NAD83 / Texas Central, US feet) -> EPSG:4326 (WGS84) for
     lat/long.
  5. Zero-pad the shapefile's plain-integer PROP_ID to match
     PropertyAccount.prop_id's 12-char zero-padded string convention, and
     update the matching PropertyAccount rows for --year from a temporary table.

A property with several parcel rows gets no coordinates, because nothing says which
parcel is meant, and a parcel row with PROP_ID 0 belongs to no property and is
skipped. ``inspect_gis`` stores a warning about each (#500), and refuses a layer with any
other id that cannot be loaded. A property whose parcel shape has no point inside it, such as
one drawn as a line, gets no coordinates either, and a warning names it (#586).

A living area, year built, state code or class code that cannot be right or does not fit
its column is ignored, and the rest of the property loads. ``inspect_gis`` stores one
warning that names such properties (#571).

A property that the parcel layer does not have loses coordinates that
``enrich_brazos_coordinates`` took from an earlier year's layer, and one warning
counts such properties (#546). A position from the county's address points or the US
Census geocoder stays until the layer has one usable position for the property (#583).
The living area that such a property has from the certified export stays only while the
layer lacks the property: a parcel's own living area replaces it, whatever it is (#585).
"""

from __future__ import annotations

import glob
import logging
import math
import shutil
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import connection, transaction

from counties.brazos.column_limits import fits_column, limits_by_column
from counties.brazos.gis_coordinates import (
    Coordinate,
    interpret_gis_coordinates,
    normalize_prop_id,
)
from counties.brazos.models import CoordinateSource, PropertyAccount
from counties.brazos.portal import (
    GIS_PAGE,
    choose_archive,
    extract_zip,
    gis_archive_link,
    offered_files,
    select_offline_source_year,
)
from counties.brazos.source_validation import retain_sources
from counties.brazos.stage_contract import (
    GisSourcePayload,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.brazos.stage_reporting import SilentStageReporter, StageReporter
from counties.common.copy_text import copy_rows
from counties.common.import_source_selection import working_source_root
from counties.common.map_layers import read_map_layer
from counties.common.models import ImportOperation

logger = logging.getLogger("brazos_cad")

#: How many properties a stored warning names, before it only counts them.
NAMED_PROPERTIES = 100

#: The fields of a property's position, which are replaced or kept together.
COORDINATE_FIELDS = ("latitude", "longitude", "coordinate_source", "coordinate_source_year")

#: The columns of the parcel layer that make up a property's address.
ADDRESS_COLUMNS = ("situs_num", "situs_stre", "situs_st_1", "situs_st_2", "situs_unit")


def _is_nan(value: object) -> bool:
    try:
        return math.isnan(value)  # type: ignore[arg-type]
    except TypeError:
        return False


def _clean_str(value: object) -> str:
    """Blank/NaN -> "". Also strips the literal text "NULL" -- confirmed the
    real export's convention for a missing string field (e.g. situs_stre is
    the literal string 'NULL' on 71,239/77,433 real rows, not an actual
    null/NaN), NOT a placeholder to display or concatenate into an address."""
    if value is None or _is_nan(value):
        return ""
    text = str(value).strip()
    return "" if text.upper() == "NULL" else text


def _join_address(*parts: object) -> str:
    return " ".join(p for p in (_clean_str(part) for part in parts) if p)


class _BuildingValues(NamedTuple):
    """What to store of a parcel row's building columns."""

    living_area: Decimal | None
    year_built: int | None
    state_class: str
    class_code: str
    #: Whether the row has a value that cannot be right or does not fit its column.
    ignored: bool


class _BuildingValueReader:
    """Reads the building values of parcel rows, leaving out what cannot be stored or be right.

    The inspection and the load both use it, so the warning names what the load leaves out.
    """

    #: The columns of the parcel layer that ``read`` uses.
    COLUMNS = ("living_are", "yr_built", "yr_blt", "state_cd", "class_cd")

    def __init__(self) -> None:
        limits = limits_by_column(PropertyAccount)
        self._area_limits = limits["living_area"]
        self._year_limits = limits["year_built"]
        fields = PropertyAccount._meta
        self._area_field = fields.get_field("living_area")
        self._state_length = fields.get_field("state_class").max_length
        self._class_length = fields.get_field("class_code").max_length

    def read(self, row: Any) -> _BuildingValues:
        area, bad_area = self._area(getattr(row, "living_are", None))
        # yr_built and yr_blt are NOT simple duplicates: on the real
        # export, both are present and disagree on ~2.4% of parcels
        # (1,503/62,058) -- always with yr_blt >= yr_built, consistent
        # with yr_blt being an "effective" year (reset by a major
        # renovation) rather than true original construction year. Prefer
        # yr_built (also the more complete field: populated on 144 rows
        # where yr_blt is 0, vs. only 1,422 the other way).
        year, bad_year = self._year(getattr(row, "yr_built", None))
        if not year:
            year, bad_effective_year = self._year(getattr(row, "yr_blt", None))
            bad_year = bad_year or bad_effective_year
        state, bad_state = self._code(getattr(row, "state_cd", None), self._state_length)
        code, bad_code = self._code(getattr(row, "class_cd", None), self._class_length)
        return _BuildingValues(
            area, year, state, code, ignored=bad_area or bad_year or bad_state or bad_code
        )

    # Each returns the value to store, and whether it ignored the one in the layer.

    def _area(self, value: Any) -> tuple[Decimal | None, bool]:
        if not _clean_str(value):
            return None, False
        try:
            # As Django reads it when it stores the value. Only a finite number passes.
            area = self._area_field.to_python(value)
        except ValidationError:
            return None, True
        if area < 0 or not fits_column(area, self._area_limits):
            return None, True
        return area, False

    def _year(self, value: Any) -> tuple[int | None, bool]:
        if not _clean_str(value):
            return None, False
        try:
            year = int(value)
        except (TypeError, ValueError, OverflowError):
            return None, True
        if year < 0 or not fits_column(year, self._year_limits):
            return None, True
        return year, False

    @staticmethod
    def _code(value: object, max_length: int) -> tuple[str, bool]:
        code = _clean_str(value)
        return ("", True) if len(code) > max_length else (code, False)


def _update_accounts(
    parcels: Mapping[str, tuple[str, _BuildingValues]],
    coordinates: Mapping[str, Coordinate],
    *,
    tax_year: int,
    layer_year: int,
) -> int:
    """Give a tax year's accounts what the layer has for them, and count those it has.

    ``parcels`` holds the address and the building values of each property in the layer. One that
    is not in ``coordinates`` has no usable position, and its account loses only a position that a
    parcel layer gave. An account that is not in ``parcels`` is not touched.
    """
    address_length = PropertyAccount._meta.get_field("situs_address").max_length
    # The table is dropped here, not at the commit: one transaction can hold several loads.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            CREATE TEMPORARY TABLE _parcel_layer (
                prop_id text PRIMARY KEY,
                situs_address text NOT NULL,
                latitude numeric,
                longitude numeric,
                living_area numeric,
                year_built integer,
                state_class text NOT NULL,
                class_code text NOT NULL
            )
            """)
        copy_rows(
            "_parcel_layer",
            (
                "prop_id",
                "situs_address",
                "latitude",
                "longitude",
                "living_area",
                "year_built",
                "state_class",
                "class_code",
            ),
            (
                (
                    prop_id,
                    # Joined from five columns, so it can be too long, and is then cut.
                    address[:address_length],
                    *coordinates.get(prop_id, (None, None)),
                    building.living_area,
                    building.year_built,
                    building.state_class,
                    building.class_code,
                )
                for prop_id, (address, building) in parcels.items()
            ),
        )
        # An address stored already is the certified export's, which wins. Without a position of its
        # own, the layer takes away only one that a parcel layer gave.
        cursor.execute(
            """
            UPDATE brazos_cad_propertyaccount AS account
            SET situs_address = CASE WHEN account.situs_address = ''
                    THEN parcel.situs_address ELSE account.situs_address END,
                situs_state = 'TX',
                living_area = parcel.living_area,
                year_built = parcel.year_built,
                state_class = parcel.state_class,
                class_code = parcel.class_code,
                latitude = CASE
                    WHEN parcel.latitude IS NOT NULL THEN parcel.latitude
                    WHEN account.coordinate_source = %(layer)s THEN NULL
                    ELSE account.latitude END,
                longitude = CASE
                    WHEN parcel.latitude IS NOT NULL THEN parcel.longitude
                    WHEN account.coordinate_source = %(layer)s THEN NULL
                    ELSE account.longitude END,
                coordinate_source = CASE
                    WHEN parcel.latitude IS NOT NULL THEN %(layer)s
                    WHEN account.coordinate_source = %(layer)s THEN ''
                    ELSE account.coordinate_source END,
                coordinate_source_year = CASE
                    WHEN parcel.latitude IS NOT NULL THEN %(layer_year)s
                    WHEN account.coordinate_source = %(layer)s THEN NULL
                    ELSE account.coordinate_source_year END
            FROM _parcel_layer AS parcel
            WHERE account.prop_id = parcel.prop_id
              AND account.tax_year = %(tax_year)s
            """,
            {
                "layer": CoordinateSource.PARCEL_LAYER.value,
                "layer_year": layer_year,
                "tax_year": tax_year,
            },
        )
        matched = cursor.rowcount
        cursor.execute("DROP TABLE _parcel_layer")
    return matched


def _offline_advice(
    options: RefreshOptions, download_dir: Path, *, extracted_year: int | None = None
) -> str:
    """What works when ``--skip-download`` finds no zip: only ways out that this state has.

    ``extracted_year`` is the year of the extracted folder that was found, if there is one.
    ``download_dir`` belongs to this run alone: a zip for the next run goes to the download folder.
    Several commands show this text, so it names no option that only one of them has.
    """
    wanted = options.source_year
    ways = []
    if extracted_year is not None and wanted in (None, extracted_year):
        ways.append("add --skip-extract if the files to load are already extracted")
    year = wanted or extracted_year
    zip_path = Path(settings.BCAD_DOWNLOAD_DIR) / (
        GIS_PAGE.archive_name(year) if year else f"{GIS_PAGE.archive_prefix}<year>.zip"
    )
    # A zip that is there already was left out, as after a recovery, and would be again.
    if not zip_path.exists():
        ways.append(f"put a zip that holds one shapefile at {zip_path}")
    if (
        extracted_year is not None
        and wanted is None
        and any(download_dir.glob(f"{GIS_PAGE.archive_prefix}*.zip"))
    ):
        ways.append("name the year of an archive already on disk")
    if options.named_year is not None:
        ways.append(
            f"drop --skip-download to fetch the GIS archive of {options.named_year}, if BCAD "
            "lists one"
        )
    else:
        refused = f", which is refused unless it is of {wanted}" if wanted else ""
        ways.append(f"drop --skip-download to fetch BCAD's newest GIS archive{refused}")
    advice = "; or ".join(ways)
    leave_out = " Leave out --skip-extract too." if options.skip_extract else ""
    return f"{advice[0].upper()}{advice[1:]}.{leave_out}"


class GisRefreshStage:
    """Prepare, persist, and clean up the GIS source for one Brazos year."""

    name = "gis"

    def __init__(self, reporter: StageReporter | None = None):
        self._reporter = reporter or SilentStageReporter()

    @property
    def stdout(self):
        return self._reporter.stdout

    @property
    def style(self):
        return self._reporter.style

    # ------------------------------------------------------------------ extract

    def _extract(self, archive: Path, extract_dir: Path, *, dry_run: bool) -> None:
        extract_zip(archive, extract_dir, dry_run=dry_run, log=self.stdout.write)

    @staticmethod
    def _find_shapefile(extract_dir: Path) -> Path | None:
        """Locate the one parcel shapefile, refusing a folder that holds several (#284).

        BCAD's 2020 to 2024 archives hold 32 layers each, and this stage does not choose
        between layers. Names starting ``._`` are metadata that macOS adds to zips.
        """
        matches = sorted(
            path
            for path in extract_dir.rglob("*.shp")
            if path.is_file() and not path.name.startswith("._")
        )
        if len(matches) > 1:
            names = ", ".join(str(path.relative_to(extract_dir)) for path in matches)
            raise CommandError(
                f"Expected one shapefile under {extract_dir}, found {len(matches)}: {names}"
            )
        return matches[0] if matches else None

    # ------------------------------------------------------------------ load

    def _load(
        self,
        shapefile_path: Path,
        tax_year: int,
        *,
        source_year: int,
    ) -> dict[str, int]:
        self.stdout.write(f"Reading {shapefile_path} ...")
        gdf = read_parcel_layer(shapefile_path, *ADDRESS_COLUMNS, *_BuildingValueReader.COLUMNS)
        self.stdout.write(f"Loaded {len(gdf)} parcel features (CRS={gdf.crs})")
        coordinates = interpret_gis_coordinates(gdf).unambiguous_coordinates

        building_values = _BuildingValueReader()
        parcels: dict[str, tuple[str, _BuildingValues]] = {}
        for row in gdf.itertuples(index=False):
            prop_id = normalize_prop_id(row.PROP_ID)
            if prop_id is None:
                # Only a row with id 0 gets here: inspection refuses any other unusable id.
                continue
            situs_address = _join_address(
                getattr(row, "situs_num", None),
                getattr(row, "situs_stre", None),
                getattr(row, "situs_st_1", None),
                getattr(row, "situs_st_2", None),
            )
            situs_unit = _clean_str(getattr(row, "situs_unit", None))
            if situs_unit:
                situs_address = f"{situs_address} {situs_unit}".strip()

            # No situs_city/situs_zip: the shapefile has no genuine situs
            # city/zip field, only situs_num/stre/st_1/st_2/unit (street
            # level). addr_city/addr_state/addr_zip are confirmed MAILING
            # fields (see module docstring) -- do not use them here, that
            # would reintroduce the exact mailing/situs conflation this
            # command exists to fix, and would overwrite the certified city
            # and ZIP load_brazos_cad stored. The update hardcodes situs_state,
            # which is safe: every Brazos County parcel is in Texas.
            # total_value/land_value/improvement_value/assessed_value:
            # deliberately NOT sourced here -- see module docstring.
            parcels[prop_id] = situs_address, building_values.read(row)

        matched = _update_accounts(parcels, coordinates, tax_year=tax_year, layer_year=source_year)
        unmatched = len(parcels) - matched
        logger.info(
            "Updated %d PropertyAccount rows from GIS shapefile (tax_year=%s); "
            "%d shapefile prop_ids had no matching PropertyAccount row",
            matched,
            tax_year,
            unmatched,
        )
        return {"matched": matched, "unmatched": unmatched}

    # ------------------------------------------------------------------ main

    def prepare(self, options: RefreshOptions) -> StagePreparation:
        """Stage a parcel shapefile without changing database rows.

        Requires an active ``county_writer(operation)`` reservation because it resolves working
        directories via ``working_source_root``.
        """
        download_dir = working_source_root(Path(settings.BCAD_DOWNLOAD_DIR))
        extract_root = working_source_root(Path(settings.BCAD_EXTRACT_DIR), extracted=True) / "gis"

        url: str | None = None
        if options.skip_download:
            source_year = select_offline_source_year(
                GIS_PAGE, options.source_year or options.tax_year, download_dir, extract_root
            )
            if source_year is None:
                raise CommandError(
                    f"--skip-download set but no BCAD GIS archive or extracted parcel "
                    f"directory was found under {download_dir} or {extract_root}. "
                    + _offline_advice(options, download_dir)
                )
        else:
            archives = offered_files(GIS_PAGE, log=self.stdout.write)
            wanted = "Latest" if options.named_year is None else "Requested"
            source_year = options.named_year or max(archives)
            url = gis_archive_link(archives, source_year)
            self.stdout.write(f"{wanted} GIS archive: {url} (year={source_year})")
            if options.source_year is not None and source_year != options.source_year:
                raise CommandError(
                    f"BCAD GIS portal selected source year {source_year}, not requested "
                    f"source year {options.source_year}."
                )

        extract_dir = extract_root / str(source_year)
        chosen = choose_archive(
            GIS_PAGE,
            source_year,
            download_dir,
            url=url,
            force=options.force,
            dry_run=options.dry_run,
            log=self.stdout.write,
        )
        archive = chosen.path
        if options.skip_download and not options.skip_extract and not archive.exists():
            raise CommandError(
                f"--skip-download set but archive not found: {archive}. "
                + _offline_advice(options, download_dir, extracted_year=source_year)
            )
        if chosen.warning is not None:
            self.stdout.write(self.style.WARNING(chosen.warning))

        if options.dry_run:
            if not options.skip_extract:
                self.stdout.write(f"[dry-run] would extract {archive} -> {extract_dir}")
            shapefile_path = None
        else:
            if not options.skip_extract:
                self._extract(archive, extract_dir, dry_run=False)
            shapefile_path = self._find_shapefile(extract_dir)
            if shapefile_path is None:
                raise CommandError(
                    f"No .shp file found under {extract_dir}. Did extraction succeed?"
                )

        target_year = options.tax_year
        if target_year is None:
            latest = (
                PropertyAccount.objects.order_by("-tax_year")
                .values_list("tax_year", flat=True)
                .first()
            )
            if latest is None:
                raise CommandError(
                    "No PropertyAccount rows exist yet -- run load_brazos_cad first, "
                    "or pass --year explicitly."
                )
            target_year = latest

        return StagePreparation(
            name=self.name,
            source_year=source_year,
            target_year=target_year,
            payload=GisSourcePayload(
                shapefile_path=shapefile_path,
                extract_dir=extract_dir,
                archive=archive,
                source_url=chosen.url,
            ),
            cleanup_paths=(extract_dir,),
        )

    def inspect(self, preparation: StagePreparation, operation: ImportOperation) -> StageResult:
        """Inspect and record evidence for prepared GIS inputs without persisting."""
        already_stored = len(operation.warnings)
        result = inspect_gis(operation, preparation)
        for warning in operation.warnings[already_stored:]:
            self.stdout.write(self.style.WARNING(warning))
        return result

    def persist(self, preparation: StagePreparation) -> StageResult:
        """Enrich the target year's CAD rows inside the caller's transaction."""
        payload = preparation.payload
        if not isinstance(payload, GisSourcePayload):
            raise TypeError("GIS stage received a preparation from another adapter")
        if payload.shapefile_path is None:
            raise CommandError("No GIS shapefile was prepared for persistence.")

        results = self._load(
            payload.shapefile_path,
            preparation.target_year,
            source_year=preparation.source_year,
        )
        cleared = _clear_older_coordinates(preparation.target_year, preparation.source_year)
        warnings = (
            (_older_coordinates_warning(cleared, preparation.source_year),) if cleared else ()
        )
        for warning in warnings:
            self.stdout.write(self.style.WARNING(warning))
        self.stdout.write(
            self.style.SUCCESS(
                f"GIS load complete for tax_year={preparation.target_year}: "
                f"{results['matched']} PropertyAccount rows updated, "
                f"{results['unmatched']} shapefile parcels had no match."
            )
        )
        return StageResult(name=self.name, metrics=results, warnings=warnings)

    def cleanup(self, preparation: StagePreparation) -> None:
        """Remove GIS extraction output after a completed refresh."""
        payload = preparation.payload
        if not isinstance(payload, GisSourcePayload):
            raise TypeError("GIS stage received a preparation from another adapter")
        if payload.extract_dir.exists():
            shutil.rmtree(payload.extract_dir, ignore_errors=True)
            self.stdout.write(self.style.SUCCESS("Cleaned up GIS extracted files."))


def shapefile_files(shapefile_path: Path) -> list[Path]:
    """List the files that make up a shapefile: those beside it that share its name."""
    beside = shapefile_path.parent.glob(glob.escape(shapefile_path.stem) + ".*")
    return sorted(path for path in beside if path.is_file())


def read_parcel_layer(shapefile_path: Path, *columns: str) -> Any:
    """Read a parcel layer's shapes, its ``PROP_ID``, and those of ``columns`` that it has."""
    wanted = {"PROP_ID", *columns}
    return read_map_layer(
        shapefile_path,
        shapefile_files(shapefile_path),
        lambda names: [name for name in names if name in wanted],
    )


def _clear_older_coordinates(tax_year: int, layer_year: int) -> int:
    """Clear coordinates of another year's layer, once the layer of ``layer_year`` is loaded.

    Coordinates that no parcel layer gave stay, also those of another year (#583).
    """
    return (
        PropertyAccount.objects.filter(
            tax_year=tax_year,
            coordinate_source=CoordinateSource.PARCEL_LAYER,
            coordinate_source_year__isnull=False,
        )
        .exclude(coordinate_source_year=layer_year)
        .update(latitude=None, longitude=None, coordinate_source="", coordinate_source_year=None)
    )


def _older_coordinates_warning(count: int, layer_year: int) -> str:
    properties = "1 property" if count == 1 else f"{count} properties"
    return (
        f"Cleared the older coordinates of {properties} that BCAD's {layer_year} parcel layer "
        "does not have."
    )


def _named(prop_ids: Sequence[str]) -> str:
    """Name the properties, up to a number that can be read."""
    count = len(prop_ids)
    named = ", ".join(prop_ids[:NAMED_PROPERTIES])
    return f"{named} and {count - NAMED_PROPERTIES} more" if count > NAMED_PROPERTIES else named


def _split_parcels_warning(prop_ids: Sequence[str]) -> str:
    count = len(prop_ids)
    affected = "1 property, which gets" if count == 1 else f"{count} properties, which get"
    return (
        f"BCAD's parcel layer has several parcels for {affected} no coordinates: "
        f"{_named(prop_ids)}."
    )


def _refused_shapes_warning(prop_ids: Sequence[str]) -> str:
    count = len(prop_ids)
    affected = "1 property, which gets" if count == 1 else f"{count} properties, which get"
    return (
        f"BCAD's parcel layer has a parcel shape with no point inside it for {affected} "
        f"no coordinates: {_named(prop_ids)}."
    )


def _ignored_values_warning(prop_ids: Sequence[str]) -> str:
    count = len(prop_ids)
    affected = "1 property" if count == 1 else f"{count} properties"
    return (
        "Ignored a living area, year built, state code or class code that cannot be right for "
        f"{affected} of BCAD's parcel layer: {_named(prop_ids)}."
    )


def _properties_with_ignored_values(frame: Any) -> list[str]:
    """The properties, in order, for which the load ignores a building value of ``frame``."""
    building_values = _BuildingValueReader()
    # Reading the other columns too would take more than twice as long.
    columns = ["PROP_ID", *(name for name in building_values.COLUMNS if name in frame)]
    ignored: dict[str, bool] = {}
    for row in frame[columns].itertuples(index=False):
        prop_id = normalize_prop_id(row.PROP_ID)
        if prop_id is not None:
            # The last row of a property wins, as it does in the load.
            ignored[prop_id] = building_values.read(row).ignored
    return sorted(prop_id for prop_id, is_ignored in ignored.items() if is_ignored)


def inspect_gis(operation: ImportOperation, preparation: StagePreparation) -> StageResult:
    """Retain the selected parcel layer and record its inspection without persisting."""
    payload = preparation.payload
    if not isinstance(payload, GisSourcePayload) or payload.shapefile_path is None:
        raise CommandError("A validated GIS preview requires a prepared parcel shapefile.")
    retain_sources(operation, preparation, shapefile_files(payload.shapefile_path))
    try:
        frame = read_parcel_layer(payload.shapefile_path, *_BuildingValueReader.COLUMNS)
        evidence = interpret_gis_coordinates(frame)
    except Exception as exc:
        raise CommandError(f"Unusable requested GIS: {exc}") from exc
    coordinates = evidence.unambiguous_coordinates
    if not coordinates:
        raise CommandError("Unusable requested GIS: no usable parcel coordinates.")
    if evidence.unusable_id_records:
        raise CommandError("Invalid canonical GIS property key.")
    if evidence.repeated_source_ids:
        operation.warnings.append(_split_parcels_warning(evidence.repeated_source_ids))
    if evidence.refused_shape_ids:
        operation.warnings.append(_refused_shapes_warning(evidence.refused_shape_ids))
    unowned = evidence.zero_id_records
    if unowned:
        parcels = "1 parcel" if unowned == 1 else f"{unowned} parcels"
        operation.warnings.append(f"Skipped {parcels} of BCAD's parcel layer whose PROP_ID is 0.")
    with_ignored_values = _properties_with_ignored_values(frame)
    if with_ignored_values:
        operation.warnings.append(_ignored_values_warning(with_ignored_values))
    return StageResult(
        name="gis",
        metrics={
            "source_records": evidence.source_records,
            "usable_coordinate_records": len(coordinates),
            "invalid_coordinate_records": evidence.invalid_coordinate_records,
        },
    )
