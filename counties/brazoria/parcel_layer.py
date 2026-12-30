"""Parcel-layer source stage for a Brazoria annual property refresh.

BCAD's current parcel layer is a monthly owner-joined shapefile, not a
tax-year-certified archive. This stage records its retrieval/as-of provenance,
places a property that has exactly one parcel row at a point inside that parcel's
shape, if there is such a point within the county's limits (converted from the
layer's coordinate system, never read from its coordinate columns), uses its
verified site/state-class fields, and never writes rolling dollar values or
certified living-area/year-built/class facts. A state code that does not fit its
column is ignored, never cut, and one warning names the properties.
"""

from __future__ import annotations

import glob
import logging
import math
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import CommandError

from counties.brazoria.gis_coordinates import interpret_gis_coordinates, normalize_prop_id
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
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.models import ImportOperation

logger = logging.getLogger("brazoria_cad")

NAMED_PROPERTY_LIMIT = 100

PROPERTY_FIELDS_UPDATED = (
    "situs_address",
    "situs_state",
    "state_class",
    "latitude",
    "longitude",
    "coordinate_source",
    "coordinate_source_year",
)

COORDINATE_SOURCE = "brazoria-cad-parcel"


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


def _row_value(row: Any, name: str) -> Any:
    for attr in (name, name.lower(), name.upper()):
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
        import geopandas as gpd

        self.stdout.write(f"Reading {shapefile_path} ...")
        gdf = gpd.read_file(shapefile_path)
        evidence = interpret_gis_coordinates(gdf)
        coordinates = evidence.unambiguous_coordinates

        layer_year = source_as_of.year if source_as_of else (source_year or tax_year)
        repeated = set(evidence.repeated_source_ids)
        updates: dict[str, dict[str, Any]] = {}
        for row in gdf.itertuples(index=False):
            raw_prop_id = _row_value(row, "prop_id")
            prop_id = normalize_prop_id(raw_prop_id)
            if prop_id is None or prop_id in repeated:
                continue
            latitude, longitude = coordinates.get(prop_id, (None, None))
            state_class, _ = _state_class(row)
            updates[prop_id] = {
                "situs_address": _clean_str(_row_value(row, "situs_disp")),
                "situs_state": "TX",
                "state_class": state_class,
                "latitude": latitude,
                "longitude": longitude,
                "coordinate_source": COORDINATE_SOURCE if latitude is not None else "",
                "coordinate_source_year": layer_year if latitude is not None else None,
            }

        matched = 0
        accounts = list(PropertyAccount.objects.filter(tax_year=tax_year))
        for account in accounts:
            fields = updates.get(account.prop_id)
            if fields is None:
                if account.coordinate_source == COORDINATE_SOURCE:
                    account.latitude = None
                    account.longitude = None
                    account.coordinate_source = ""
                    account.coordinate_source_year = None
                continue
            matched += 1
            if fields["latitude"] is not None:
                account.latitude = fields["latitude"]
                account.longitude = fields["longitude"]
                account.coordinate_source = fields["coordinate_source"]
                account.coordinate_source_year = fields["coordinate_source_year"]
            else:
                account.latitude = None
                account.longitude = None
                account.coordinate_source = ""
                account.coordinate_source_year = None
            if fields["situs_address"] and not account.situs_address:
                account.situs_address = fields["situs_address"]
            if fields["state_class"]:
                account.state_class = fields["state_class"]
            account.situs_state = fields["situs_state"]
        if accounts:
            PropertyAccount.objects.bulk_update(
                accounts, list(PROPERTY_FIELDS_UPDATED), batch_size=5000
            )
        unmatched = len(updates) - matched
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
                    "No PropertyAccount rows exist yet -- run load_brazoria_cad and apply "
                    "its candidate in Django admin, or pass --year explicitly."
                )
            target_year = latest

        source_file = None
        source_as_of: date | None = None
        source_identity = ""
        archive = download_dir / parcel_archive_name()
        existing = archive.exists() and archive.stat().st_size > 0
        use_existing = bool(not options.skip_download and existing and not options.force)
        if options.skip_download or use_existing:
            if not existing and not options.skip_extract:
                raise CommandError(f"--skip-download set but archive not found: {archive}.")
            if existing:
                cached_identity, cached_modified, _ = read_archive_provenance(archive)
                source_identity = cached_identity
                source_as_of = _modified_date(cached_modified)
                if source_as_of is None:
                    source_as_of = date.fromtimestamp(archive.stat().st_mtime)
                source_year = source_as_of.year
            else:
                source_year = options.source_year or target_year
        else:
            page = fetch_page(DOWNLOAD_PAGE_URL)
            source_file = offered_parcel_layer(page, DOWNLOAD_PAGE_URL)
            source_as_of = _modified_date(source_file.modified)
            source_identity = source_file.identity
            source_year = source_as_of.year if source_as_of else target_year

        extract_dir = extract_root / "gis" / str(source_year)
        if source_file is not None:
            chosen = fetch_pcloud_file(
                source_file,
                archive,
                force=options.force,
                dry_run=options.dry_run,
                log=self.stdout.write,
            )
            source_identity = source_identity or source_file.identity
        else:
            chosen = ChosenArchive(
                archive, "", warn_of_newer_version(archive) if archive.exists() else None
            )
            source_identity = source_identity or archive.name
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

    It loads no row of a property that has several, so those are not among them.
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
    import geopandas as gpd

    payload = preparation.payload
    if not isinstance(payload, ParcelSourcePayload) or payload.shapefile_path is None:
        raise CommandError("A validated parcel-layer preview requires a prepared shapefile.")
    retain_sources(operation, preparation, shapefile_files(payload.shapefile_path))
    try:
        frame = gpd.read_file(payload.shapefile_path)
        evidence = interpret_gis_coordinates(frame)
    except Exception as exc:
        raise CommandError(f"Unusable requested parcel layer: {exc}") from exc
    coordinates = evidence.unambiguous_coordinates
    if not coordinates:
        raise CommandError("Unusable requested parcel layer: no usable parcel coordinates.")
    if evidence.unusable_id_records:
        count = evidence.unusable_id_records
        parcels = "1 parcel" if count == 1 else f"{count} parcels"
        operation.warnings.append(
            f"Skipped {parcels} of BCAD's parcel layer with an unusable prop_id."
        )
    if evidence.repeated_source_ids:
        operation.warnings.append(_split_parcels_warning(evidence.repeated_source_ids))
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
