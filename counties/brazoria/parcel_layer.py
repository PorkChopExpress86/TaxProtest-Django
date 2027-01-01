"""Parcel-layer source stage for a Brazoria annual property refresh.

BCAD's current parcel layer is a monthly owner-joined shapefile, not a
tax-year-certified archive. This stage records its retrieval/as-of provenance
and places a property at a point inside its parcel's shape, if there is such a
point within the county's limits (converted from the layer's coordinate system,
never read from its coordinate columns). A property with several parcels is
placed in its largest one when all lie within 500 metres of each other, and
otherwise has no position. The stage uses the verified site/state-class fields
of a property with one parcel, and never writes rolling dollar values or
certified living-area/year-built/class facts. A state code that does not fit its
column is ignored, never cut, and one warning names the properties.
"""

from __future__ import annotations

import glob
import logging
import math
from collections.abc import Mapping
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, transaction

from counties.brazoria.gis_coordinates import (
    Coordinate,
    find_column,
    interpret_gis_coordinates,
    normalize_prop_id,
)
from counties.brazoria.models import PropertyAccount
from counties.brazoria.portal import (
    DOWNLOAD_PAGE_URL,
    ChosenArchive,
    extract_zip,
    fetch_page,
    fetch_pcloud_file,
    offered_parcel_layer,
    parcel_archive_name,
    read_archive_provenance,
)
from counties.brazoria.source_validation import retain_sources
from counties.brazoria.stage_contract import (
    ParcelSourcePayload,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.brazoria.stage_reporting import SilentStageReporter, StageReporter
from counties.common.copy_text import copy_rows
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.map_layers import read_map_layer
from counties.common.models import ImportOperation

logger = logging.getLogger("brazoria_cad")

NAMED_PROPERTY_LIMIT = 100

COORDINATE_SOURCE = "brazoria-cad-parcel"

#: The columns of the parcel layer whose values are read, under a name that ``_spellings`` gives.
VALUE_COLUMNS = ("prop_id", "situs_disp", "state_cd")


def _is_nan(value: object) -> bool:
    try:
        return math.isnan(value)  # type: ignore[arg-type]
    except TypeError:
        return False


def _clean_str(value: object) -> str:
    if value is None or _is_nan(value):
        return ""
    text = str(value).strip()
    return "" if text.upper() in {"NULL", "NONE"} else text


def _spellings(name: str) -> tuple[str, ...]:
    return (name, name.lower(), name.upper())


def _row_value(row: Any, name: str) -> Any:
    for attr in _spellings(name):
        if hasattr(row, attr):
            return getattr(row, attr)
    return None


def _state_class(row: Any) -> tuple[str, bool]:
    """The state code of a parcel row, and whether one was ignored that does not fit its column."""
    code = _clean_str(_row_value(row, "state_cd"))
    limit = PropertyAccount._meta.get_field("state_class").max_length
    if limit is not None and len(code) > limit:
        return "", True
    return code, False


def _update_accounts(
    facts: Mapping[str, tuple[str, str]],
    coordinates: Mapping[str, Coordinate],
    *,
    tax_year: int,
    layer_year: int,
) -> int:
    """Give a tax year's accounts what the layer has for them, and count those it has.

    ``facts`` holds the address and the state class of each property in the layer. One that is not
    in ``coordinates`` has no usable point, and its account loses any position. An account that is
    not in ``facts`` loses only a position that a parcel layer gave.
    """
    values = {"source": COORDINATE_SOURCE, "tax_year": tax_year, "layer_year": layer_year}
    # The table is dropped here, not at the commit: one transaction can hold several loads.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            CREATE TEMPORARY TABLE _parcel_layer (
                prop_id text PRIMARY KEY,
                situs_address text NOT NULL,
                state_class text NOT NULL,
                latitude numeric,
                longitude numeric
            )
            """)
        copy_rows(
            "_parcel_layer",
            ("prop_id", "situs_address", "state_class", "latitude", "longitude"),
            (
                (prop_id, *texts, *coordinates.get(prop_id, (None, None)))
                for prop_id, texts in facts.items()
            ),
        )
        cursor.execute(
            """
            UPDATE brazoria_cad_propertyaccount AS account
            SET latitude = NULL,
                longitude = NULL,
                coordinate_source = '',
                coordinate_source_year = NULL
            WHERE account.tax_year = %(tax_year)s
              AND account.coordinate_source = %(source)s
            """,
            values,
        )
        cursor.execute(
            """
            UPDATE brazoria_cad_propertyaccount AS account
            SET latitude = parcel.latitude,
                longitude = parcel.longitude,
                coordinate_source =
                    CASE WHEN parcel.latitude IS NULL THEN '' ELSE %(source)s END,
                coordinate_source_year =
                    CASE WHEN parcel.latitude IS NULL THEN NULL ELSE %(layer_year)s END,
                situs_state = 'TX',
                situs_address = CASE WHEN account.situs_address = ''
                    THEN parcel.situs_address ELSE account.situs_address END,
                state_class = CASE WHEN parcel.state_class = ''
                    THEN account.state_class ELSE parcel.state_class END
            FROM _parcel_layer AS parcel
            WHERE account.prop_id = parcel.prop_id
              AND account.tax_year = %(tax_year)s
            """,
            values,
        )
        matched = cursor.rowcount
        cursor.execute("DROP TABLE _parcel_layer")
    return matched


def _modified_date(raw: str) -> date | None:
    try:
        return parsedate_to_datetime(raw).date()
    except (TypeError, ValueError, OverflowError):
        return None


class ParcelLayerStage:
    """Prepare, persist, and clean up the parcel-layer source for one Brazoria year."""

    name = "gis"

    def __init__(self, reporter: StageReporter | None = None):
        self._reporter = reporter or SilentStageReporter()

    @property
    def stdout(self):
        return self._reporter.stdout

    @property
    def style(self):
        return self._reporter.style

    def _extract(self, archive: Path, extract_dir: Path, *, dry_run: bool) -> None:
        extract_zip(archive, extract_dir, dry_run=dry_run, log=self.stdout.write)

    @staticmethod
    def _find_shapefile(extract_dir: Path) -> Path | None:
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

    def _load(
        self,
        shapefile_path: Path,
        tax_year: int,
        *,
        source_year: int | None = None,
        source_identity: str = "",
        source_as_of: date | None = None,
    ) -> dict[str, Any]:
        self.stdout.write(f"Reading {shapefile_path} ...")
        gdf = read_parcel_layer(shapefile_path)
        evidence = interpret_gis_coordinates(gdf)
        coordinates = evidence.coordinates

        repeated = set(evidence.repeated_source_ids)
        unplaced = set(evidence.unplaced_repeated_ids)
        # The address and the state class of each property that the layer places or empties.
        facts: dict[str, tuple[str, str]] = {}
        for row in gdf.itertuples(index=False):
            prop_id = normalize_prop_id(_row_value(row, "prop_id"))
            if prop_id is None or prop_id in unplaced:
                continue
            if prop_id in repeated:  # Its rows can disagree, so only the position is taken.
                facts[prop_id] = "", ""
            else:
                facts[prop_id] = _clean_str(_row_value(row, "situs_disp")), _state_class(row)[0]

        matched = _update_accounts(
            facts,
            coordinates,
            tax_year=tax_year,
            layer_year=source_as_of.year if source_as_of else (source_year or tax_year),
        )
        unmatched = len(facts) - matched
        logger.info(
            "Parcel layer updated %d PropertyAccount rows (tax_year=%s); %d parcel ids unmatched",
            matched,
            tax_year,
            unmatched,
        )
        return {
            "matched": matched,
            "unmatched": max(0, unmatched),
            "source_records": evidence.source_records,
            "usable_coordinate_records": len(coordinates),
            "invalid_coordinate_records": evidence.invalid_coordinate_records,
            "parcel_source_as_of": source_as_of.isoformat() if source_as_of else "",
            "parcel_source_identity": source_identity,
        }

    def prepare(self, options: RefreshOptions) -> StagePreparation:
        download_dir = working_source_root(Path(settings.BRAZORIA_DOWNLOAD_DIR))
        extract_root = working_source_root(Path(settings.BRAZORIA_EXTRACT_DIR), extracted=True)

        target_year = options.tax_year
        if target_year is None:
            latest = (
                PropertyAccount.objects.order_by("-tax_year")
                .values_list("tax_year", flat=True)
                .first()
            )
            if latest is None:
                raise CommandError(
                    "No PropertyAccount rows exist yet -- run load_brazoria_cad first, or pass "
                    "--year explicitly."
                )
            target_year = latest

        archive = download_dir / parcel_archive_name()
        if options.skip_download:
            if not (archive.exists() and archive.stat().st_size > 0) and not options.skip_extract:
                raise CommandError(f"--skip-download set but archive not found: {archive}.")
            chosen = ChosenArchive(
                archive, "", warn_of_newer_version(archive) if archive.exists() else None
            )
        else:
            page = fetch_page(DOWNLOAD_PAGE_URL)
            chosen = fetch_pcloud_file(
                offered_parcel_layer(page, DOWNLOAD_PAGE_URL),
                archive,
                force=options.force,
                dry_run=options.dry_run,
                log=self.stdout.write,
                replace_other=True,
            )

        source_identity = archive.name
        source_as_of: date | None = None
        source_year = options.source_year or target_year
        if archive.exists():
            source_identity, modified, _ = read_archive_provenance(archive)
            # Without a date from BCAD, the day of the download or of the file put there counts.
            source_as_of = _modified_date(modified) or date.fromtimestamp(archive.stat().st_mtime)
            source_year = source_as_of.year
        extract_dir = extract_root / "gis" / str(source_year)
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

        return StagePreparation(
            name=self.name,
            source_year=source_year,
            target_year=target_year,
            payload=ParcelSourcePayload(
                shapefile_path=shapefile_path,
                extract_dir=extract_dir,
                archive=archive,
                source_url=chosen.url,
                source_identity=source_identity,
                source_as_of=source_as_of,
            ),
        )

    def inspect(self, preparation: StagePreparation, operation: ImportOperation) -> StageResult:
        already_stored = len(operation.warnings)
        result = inspect_parcel_layer(operation, preparation)
        for warning in operation.warnings[already_stored:]:
            self.stdout.write(self.style.WARNING(warning))
        return result

    def persist(self, preparation: StagePreparation) -> StageResult:
        payload = preparation.payload
        if not isinstance(payload, ParcelSourcePayload):
            raise TypeError("Parcel-layer stage received a preparation from another adapter")
        if payload.shapefile_path is None:
            raise CommandError("No parcel shapefile was prepared for persistence.")
        results = self._load(
            payload.shapefile_path,
            preparation.target_year,
            source_year=preparation.source_year,
            source_identity=payload.source_identity,
            source_as_of=payload.source_as_of,
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Parcel layer load complete for tax_year={preparation.target_year}: "
                f"{results['matched']} PropertyAccount rows updated, "
                f"{results['unmatched']} parcel features had no match."
            )
        )
        return StageResult(name=self.name, metrics=results)


def shapefile_files(shapefile_path: Path) -> list[Path]:
    beside = shapefile_path.parent.glob(glob.escape(shapefile_path.stem) + ".*")
    return sorted(path for path in beside if path.is_file())


def read_parcel_layer(shapefile_path: Path) -> Any:
    """Read a parcel layer's shapes and the columns that an import uses.

    The positions take ``prop_id`` in any letter case, the values only in the spellings of
    ``_row_value``.
    """

    def choose(names: list[str]) -> list[str]:
        wanted = {spelling for column in VALUE_COLUMNS for spelling in _spellings(column)}
        wanted.add(find_column(names, "prop_id") or "")
        return [name for name in names if name in wanted]

    return read_map_layer(shapefile_path, shapefile_files(shapefile_path), choose)


def _named(prop_ids: tuple[str, ...]) -> str:
    named = ", ".join(prop_ids[:NAMED_PROPERTY_LIMIT])
    others = len(prop_ids) - NAMED_PROPERTY_LIMIT
    return f"{named} and {others} more" if others > 0 else named


def _split_parcels_warning(prop_ids: tuple[str, ...]) -> str:
    count = len(prop_ids)
    affected = "1 property, which gets" if count == 1 else f"{count} properties, which get"
    return (
        f"BCAD's parcel layer has several parcels for {affected} no coordinates: "
        f"{_named(prop_ids)}."
    )


def _ignored_state_codes(frame: Any, repeated: tuple[str, ...]) -> tuple[str, ...]:
    """The properties whose state code ``ParcelLayerStage._load`` ignores, in order.

    It takes no code for a property that has several rows, so those are not among them.
    """
    ignored = set()
    for row in frame.itertuples(index=False):
        prop_id = normalize_prop_id(_row_value(row, "prop_id"))
        if prop_id is not None and _state_class(row)[1]:
            ignored.add(prop_id)
    return tuple(sorted(ignored.difference(repeated)))


def _ignored_state_codes_warning(prop_ids: tuple[str, ...]) -> str:
    properties = "1 property" if len(prop_ids) == 1 else f"{len(prop_ids)} properties"
    return (
        f"Ignored a state code that does not fit its column for {properties} of BCAD's parcel "
        f"layer: {_named(prop_ids)}."
    )


def inspect_parcel_layer(operation: ImportOperation, preparation: StagePreparation) -> StageResult:
    payload = preparation.payload
    if not isinstance(payload, ParcelSourcePayload) or payload.shapefile_path is None:
        raise CommandError("A validated parcel-layer preview requires a prepared shapefile.")
    retain_sources(operation, preparation, shapefile_files(payload.shapefile_path))
    try:
        frame = read_parcel_layer(payload.shapefile_path)
        evidence = interpret_gis_coordinates(frame)
    except Exception as exc:
        raise CommandError(f"Unusable requested parcel layer: {exc}") from exc
    coordinates = evidence.coordinates
    if not coordinates:
        raise CommandError("Unusable requested parcel layer: no usable parcel coordinates.")
    if evidence.unusable_id_records:
        count = evidence.unusable_id_records
        parcels = "1 parcel" if count == 1 else f"{count} parcels"
        operation.warnings.append(
            f"Skipped {parcels} of BCAD's parcel layer with an unusable prop_id."
        )
    if evidence.unplaced_repeated_ids:
        operation.warnings.append(_split_parcels_warning(evidence.unplaced_repeated_ids))
    unowned = evidence.zero_id_records
    if unowned:
        parcels = "1 parcel" if unowned == 1 else f"{unowned} parcels"
        operation.warnings.append(
            f"Skipped {parcels} of BCAD's parcel layer whose prop_id is empty or 0."
        )
    ignored = _ignored_state_codes(frame, evidence.repeated_source_ids)
    if ignored:
        operation.warnings.append(_ignored_state_codes_warning(ignored))
    return StageResult(
        name="gis",
        metrics={
            "source_records": evidence.source_records,
            "usable_coordinate_records": len(coordinates),
            "invalid_coordinate_records": evidence.invalid_coordinate_records,
            "unusable_id_records": evidence.unusable_id_records,
        },
    )
