"""Certified CAD source stage for a Brazos annual property refresh.

Pipeline:
  1. Scrape BCAD's certified-data-downloads portal (``BCAD_PORTAL_URL``) to locate the
     certified .zip archive for --year (the latest one when --year is omitted). Stop when
     that year has more than one.
  2. Stream-download the archive into BCAD_DOWNLOAD_DIR. Without --force, a
     zip already there is used instead, with a warning unless BCAD's file is
     known to have the same size.
  3. Extract the archive to BCAD_EXTRACT_DIR/<year>/ and locate the real
     (timestamp-prefixed) APPRAISAL_*.TXT files.
  4. Parse each fixed-width .TXT file (see counties/brazos/parsers/pacs.py for the
     verified field layout) and write its rows with COPY, scoped to (and replacing)
     only that tax_year's existing rows.

Only fields with reliable evidence from a real export are ingested — see
counties/brazos/models.py and counties/brazos/parsers/pacs.py docstrings for exactly
which fields are and aren't populated. On PropertyAccount, the property's street address,
city and ZIP, the certified market, land and improvement values and the two cap amounts
come from APPRAISAL_INFO.TXT, assessed_value comes from APPRAISAL_ENTITY_INFO.TXT, and
state_class is left to the GIS stage. APPRAISAL_ENTITY.TXT isn't ingested at all, since
it's an id/code lookup, not an entity master.

APPRAISAL_ENTITY_INFO.TXT is ingested into counties.common.tax_models.PropertyJurisdictionExemption
(county="brazos") -- NOT a brazos_cad model. That table is shared with Harris
(see wayfinder ticket #9): counties.common.tax_impact.calculate_tax_impact() is reused
verbatim across counties once its three backing tables (TaxUnitRate,
PropertyJurisdictionExemption, AssessmentHistory) carry a matching county's
rows. Deletes here are always scoped by county="brazos" to avoid touching
Harris's rows in the same tables.

IMPORTANT ordering dependency: this stage's APPRAISAL_INFO.TXT step does a
full delete-then-recreate of ALL PropertyAccount rows for --year (see
_load_file). GIS enrichment must therefore run afterward. For a normal
current-year refresh, use ``refresh_brazos_annual`` instead: it prepares
year-matched CAD and GIS sources, publishes both stages in one transaction,
and cleans extraction output only after that transaction succeeds. This
low-level command is a targeted CAD source recovery adapter; after using it,
run ``load_brazos_gis --year YYYY`` before relying on GIS fields.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, cast

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, models, transaction
from django.utils import timezone

from counties.brazos.column_limits import fits_column, limits_by_column
from counties.brazos.models import (
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazos.parsers import pacs
from counties.brazos.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    PACS_FILE_DESCRIPTIONS,
    EntityInfoRow,
    PacsFileDescription,
    iter_pacs_records,
    open_pacs_reader,
    predates_circuit_breaker,
    row_fingerprint,
)
from counties.brazos.portal import (
    BCAD_PORTAL_URL,
    CERTIFIED_PAGE,
    choose_archive,
    extract_zip,
    offered_files,
    resolve_timestamped_file,
    select_offline_source_year,
    several_exports_message,
)
from counties.brazos.source_validation import retain_sources
from counties.brazos.stage_contract import (
    CadStagePayload,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.brazos.stage_reporting import SilentStageReporter, StageReporter
from counties.brazos.tax_units import whole_property_rank
from counties.common.copy_text import (
    NUL_REFUSAL,
    copy_rows,
    replace_year,
    replace_year_with_text,
    temporary_table,
)
from counties.common.import_source_selection import working_source_root
from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

if TYPE_CHECKING:
    from hcad_fast import PacsProblem

logger = logging.getLogger("brazos_cad")

_Record = TypeVar("_Record", bound=Mapping[str, object])


# Only these three exemption-amount fields are ingested -- see the
# ENTITY_INFO_LAYOUT docstring in parsers/pacs.py for why dv_amt and the
# ab/en/fr/... block are excluded. Order controls exemption_code assignment.
EXEMPTION_AMOUNT_FIELDS: tuple[tuple[str, str], ...] = (
    ("hs_amt", "HS"),
    ("ov65_amt", "OV65"),
    ("dp_amt", "DP"),
)

# APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT's attribute_type -> the single
# PropertyBuildingCharacteristic field it maps to. "Plumbing" is handled
# separately (parses into bathrooms + half_baths, not a plain pass-through).
# Anything NOT in this dict and not "Plumbing" is treated as a
# PropertyExtraFeature row instead (fireplaces, patios, carports, pools,
# built-ins, free-text "Other Feature" entries) -- a closed allowlist here
# would silently drop any attribute type BCAD adds in a future export.
WIDE_ATTRIBUTE_FIELDS: dict[str, str] = {
    "Number of Bedrooms": "bedrooms",
    "Number of Rooms": "room_count",
    "Exterior Wall": "exterior_wall",
    "Foundation": "foundation",
    "Roof Covering": "roof_covering",
    "Heating/Cooling": "heating_cooling",
    "Interior Finish": "interior_finish",
    "Construction Style": "construction_style",
    "Flooring": "flooring",
}

# "Plumbing" attribute values are messy real-world free text -- matched
# against real 2025 export data (43,495 rows, 35 distinct value shapes,
# these patterns cover 43,485/43,495 = 99.98%). Order matters: fraction-style
# ("2 1/2") must be checked before plain slash ("2/1") since both use "/".
_BATHROOM_FRACTION_RE = re.compile(r"^(\d+)[\s,-]+1/2\s*(?:EA)?$", re.IGNORECASE)
_BATHROOM_DECIMAL_RE = re.compile(r"^(\d+)\.5$")
_BATHROOM_SLASH_RE = re.compile(r"^(\d+)[/\\](\d+)$")
_BATHROOM_PLAIN_RE = re.compile(r"^(\d+)$")


def _parse_bathrooms(raw: str) -> tuple[Decimal | None, int | None]:
    """Parse a "Plumbing" attribute value into (full_baths, half_baths).
    Returns (None, None) for the small remainder of unparseable free text
    (e.g. "1 3/4") rather than guessing."""
    text = raw.strip()
    match = _BATHROOM_FRACTION_RE.match(text)
    if match:
        return Decimal(match.group(1)), 1
    match = _BATHROOM_DECIMAL_RE.match(text)
    if match:
        return Decimal(match.group(1)), 1
    match = _BATHROOM_SLASH_RE.match(text)
    if match:
        return Decimal(match.group(1)), int(match.group(2))
    match = _BATHROOM_PLAIN_RE.match(text)
    if match:
        return Decimal(match.group(1)), 0
    return None, None


def _attr_int_or_none(raw: str) -> int | None:
    """For "Number of Bedrooms"/"Number of Rooms" -- blank or non-numeric -> None."""
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _require_matching_tax_year(filename: str, record_year: int | None, tax_year: int) -> None:
    """Reject a source row whose in-record tax year does not match ``tax_year``."""
    if record_year is not None and record_year != tax_year:
        raise CommandError(
            f"{filename}: record tax_year {record_year} does not match requested {tax_year}."
        )


# Explicit load order differs from PACS_FILE_DESCRIPTIONS because rollups
# require APPRAISAL_IMPROVEMENT_INFO.TXT before APPRAISAL_IMPROVEMENT_DETAIL.TXT
# and APPRAISAL_INFO.TXT before APPRAISAL_ENTITY_INFO.TXT.
CAD_LOAD_ORDER: tuple[PacsFileDescription, ...] = (
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
)


def _parsed_names(description: PacsFileDescription) -> tuple[str, ...]:
    """The fields that each parsed row of a file has."""
    return tuple(description.parse_fn(" " * description.minimum_length))


class CadRefreshStage:
    """Prepare, persist, and clean up the certified CAD source for one year."""

    name = "cad"

    _PLAIN_LOAD_MODELS: ClassVar[dict[PacsFileDescription, type]] = {
        INFO_DESCRIPTION: PropertyAccount,
        LAND_DETAIL_DESCRIPTION: PropertyLand,
        IMPROVEMENT_INFO_DESCRIPTION: PropertyImprovement,
    }

    def __init__(self, reporter: StageReporter | None = None):
        self._reporter = reporter or SilentStageReporter()

    @property
    def stdout(self):
        return self._reporter.stdout

    @property
    def style(self):
        return self._reporter.style

    # ------------------------------------------------------------------ choose

    def _choose_export(self, year: int | None) -> tuple[str, int]:
        """Return (absolute_url, year) for a certified archive that BCAD's page lists.

        With ``year``, take the export for that year; without it, the newest dated
        one, or the last on the page, with year 0, when none has a year. Raises
        ``CommandError`` before anything is downloaded when the page lists no
        certified export, none for ``year``, or more than one for the year to take.
        """
        exports = offered_files(CERTIFIED_PAGE, log=self.stdout.write)
        offered = sorted(export_year for export_year in exports if export_year is not None)
        if year is not None and year not in exports:
            raise CommandError(
                f"BCAD portal has no certified archive for {year} "
                f"(offered: {', '.join(map(str, offered)) or 'none with a year'})."
            )
        chosen_year = max(offered, default=None) if year is None else year
        addresses = exports[chosen_year]
        if chosen_year is not None and len(addresses) > 1:
            raise CommandError(several_exports_message(chosen_year, addresses))
        absolute_url = addresses[-1]
        wanted = "Latest" if year is None else "Requested"
        self.stdout.write(f"{wanted} archive: {absolute_url} (year={chosen_year or 'unknown'})")
        return absolute_url, chosen_year or 0

    # ------------------------------------------------------------------ extract

    def _extract(self, archive: Path, extract_dir: Path, *, dry_run: bool) -> None:
        extract_zip(archive, extract_dir, dry_run=dry_run, log=self.stdout.write)

    @staticmethod
    def _resolve_text_files(extract_dir: Path) -> dict[str, Path]:
        """Map each expected APPRAISAL_*.TXT filename to a real path on disk
        (see ``resolve_timestamped_file`` for the timestamp-prefix/newest-
        match rationale)."""
        out: dict[str, Path] = {}
        # Load order: recorded sources, warnings and replay messages follow it (ADR-0024).
        for description in CAD_LOAD_ORDER:
            resolved = resolve_timestamped_file(extract_dir, description.filename)
            if resolved is not None:
                out[description.filename] = resolved
        return out

    # ------------------------------------------------------------------ ingest

    def _iter_unique_records(
        self, text_file: Path, parse_fn: Callable[[str], _Record]
    ) -> Iterator[_Record]:
        """Yield each parsed record once, dropping exact duplicate source rows.

        Certified exports do repeat rows byte for byte (the 2026 export has 370
        in APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT and no conflicting ones), so
        rejecting the source would block every real import. Dropping them here
        keeps persist from raising IntegrityError on unique-constrained tables
        and from doubling PropertyExtraFeature, which has no unique constraint.
        Inspection counts the same duplicates into ``duplicates_by_file`` and
        still rejects rows that share a key but differ.
        """
        seen: set[bytes] = set()
        duplicates = 0
        for source_record in iter_pacs_records(text_file):
            fields = parse_fn(source_record.text)
            # A digest keeps memory flat on the ~670k-row entity file.
            fingerprint = row_fingerprint(fields)
            if fingerprint in seen:
                duplicates += 1
                continue
            seen.add(fingerprint)
            yield fields
        if duplicates:
            logger.warning("%s: dropped %d exact duplicate source rows", text_file.name, duplicates)

    def _iter_year_matched_records(
        self, description: PacsFileDescription, text_file: Path, tax_year: int
    ) -> Iterator[dict[str, Any]]:
        """Yield unique parsed records, checking that any record year present is ``tax_year``."""
        for record in self._iter_unique_records(text_file, description.parse_fn):
            _require_matching_tax_year(description.filename, record.get("tax_year"), tax_year)
            yield dict(record)

    def _load_file(self, description: PacsFileDescription, text_file: Path, tax_year: int) -> int:
        # Scoped to this tax_year (not a blind TRUNCATE) so re-running for one
        # year doesn't destroy other years' already-loaded data.
        if description is LAND_DETAIL_DESCRIPTION:
            return self._load_as_read(description, text_file, tax_year)
        return replace_year(
            self._PLAIN_LOAD_MODELS[description],
            _parsed_names(description),
            self._iter_year_matched_records(description, text_file, tax_year),
            tax_year=tax_year,
            source_file=text_file.name,
            log=logger,
        )

    def _load_as_read(
        self, description: PacsFileDescription, text_file: Path, tax_year: int
    ) -> int:
        """Load a file whose rows are stored as they are read, straight from the Rust reader."""
        filename = description.filename
        names = [spec.name for spec in description.layout if spec.name != "tax_year"]

        def blocks(common: Sequence[str | None]) -> Iterator[bytes]:
            reader = open_pacs_reader(
                text_file,
                description.layout,
                expected={"tax_year": tax_year},
                copy=names,
                constants=common,
            )
            for batch in reader:
                # Inspection refused the other problems. What is left is stored as it is read.
                for problem in batch.problems:
                    if problem.kind == "unexpected":
                        _require_matching_tax_year(filename, problem.value, tax_year)
                    elif problem.kind == "nul":
                        raise ValueError(NUL_REFUSAL)
                yield batch.copy_text
            if reader.duplicates:
                logger.warning(
                    "%s: dropped %d exact duplicate source rows", text_file.name, reader.duplicates
                )

        return replace_year_with_text(
            self._PLAIN_LOAD_MODELS[description],
            names,
            blocks,
            tax_year=tax_year,
            source_file=text_file.name,
            log=logger,
        )

    def _load_improvement_detail(self, text_file: Path, tax_year: int) -> int:
        """Load PropertyImprovementDetail rows and roll up year_built onto
        PropertyImprovement (APPRAISAL_IMPROVEMENT_INFO.TXT carries no
        year_built of its own — only per-detail-row values exist, and one
        improvement typically has several detail rows). The representative
        year_built picked per (prop_id, imp_id) is the one from its highest-detail_value
        row (the dominant structural component, usually the main area).

        It comes from the parsed rows: the stored ones have no year built, and their values are
        rounded.
        """
        # The value of the most valuable row with a year, and that year. The first of equals stays.
        # Keyed by (prop_id, imp_id): imp_id alone repeats across properties.
        best: dict[tuple[str, str], tuple[Decimal, int]] = {}

        def details() -> Iterator[dict[str, Any]]:
            for fields in self._iter_year_matched_records(
                IMPROVEMENT_DETAIL_DESCRIPTION, text_file, tax_year
            ):
                year_built = fields.pop("year_built")
                detail_value = fields["detail_value"] or Decimal("0")
                key = (fields["prop_id"], fields["imp_id"])
                if year_built is not None and (key not in best or detail_value > best[key][0]):
                    best[key] = (detail_value, year_built)
                yield fields

        with transaction.atomic():
            loaded = replace_year(
                PropertyImprovementDetail,
                (n for n in _parsed_names(IMPROVEMENT_DETAIL_DESCRIPTION) if n != "year_built"),
                details(),
                tax_year=tax_year,
                source_file=text_file.name,
                log=logger,
            )
            with (
                temporary_table(
                    "_improvement_year",
                    {"prop_id": "text", "imp_id": "text", "year_built": "integer"},
                    ((*key, year_built) for key, (_, year_built) in best.items()),
                ),
                connection.cursor() as cursor,
            ):
                cursor.execute(
                    """
                    UPDATE brazos_cad_propertyimprovement AS improvement
                    SET year_built = best.year_built
                    FROM _improvement_year AS best
                    WHERE improvement.prop_id = best.prop_id
                      AND improvement.imp_id = best.imp_id
                      AND improvement.tax_year = %s
                    """,
                    [tax_year],
                )
                logger.info(
                    "Rolled up year_built onto %d PropertyImprovement rows", cursor.rowcount
                )
        return loaded

    def _load_entity_info(self, text_file: Path, tax_year: int) -> int:
        """Load PropertyJurisdictionExemption rows (shared with Harris, see
        wayfinder ticket #9) from APPRAISAL_ENTITY_INFO.TXT, and roll up
        each property's assessed_value onto PropertyAccount.

        One source line = one (property, taxing entity) association. Always
        emits a "base" row (exemption_code="") carrying that entity's
        gross assessed value -- this is what tells tax_impact.py the
        property owes tax to this entity at all, matching how a property
        with no exemption on a given unit is still represented by Harris's
        own import_jur_exemptions data (see data/tests/test_tax_impact.py).
        Plus one additional row per non-zero exemption amount field.

        The assessed_value rollup exists because PropertyAccount.assessed_value
        is NOT sourced from the GIS shapefile (load_brazos_gis) -- verified
        against BCAD's own live property search that the shapefile linked as
        "<year> Certified" is actually a rolling current/preliminary snapshot,
        not a frozen certified-year archive (confirmed via a real property:
        our shapefile-derived value matched the *next* year's page, not the
        target year's). This file's assessed_val, by contrast, is confirmed
        genuinely tax_year-accurate (it's what the exemption-offset
        verification in docs/research/brazos-exemptions.md cross-checked
        against BCAD's published exemption amounts). A taxing unit that covers
        only part of a property has only that part's value, so the figure comes
        from the row that covers the whole property (``whole_property_rank``).
        """
        assessed_value_by_prop: dict[str, Decimal] = {}
        rank_by_prop: dict[str, tuple[bool, int, Decimal]] = {}
        columns = (
            *("tax_year", "county", "source", "created_at", "updated_at"),
            *("account_number", "tax_unit_code", "tax_unit_name"),
            *("exemption_code", "exemption_description", "exemption_amount"),
            *("taxable_value", "assessed_value"),
        )
        now = timezone.now()
        given = (tax_year, "brazos", text_file.name, now, now)

        def exemptions() -> Iterator[tuple[object, ...]]:
            """The rows in ``columns``."""
            for record in self._iter_year_matched_records(
                ENTITY_INFO_DESCRIPTION, text_file, tax_year
            ):
                fields = cast(EntityInfoRow, record)
                prop_id = fields["prop_id"]
                taxable_value = fields["taxable_value"]
                assessed_value = fields["assessed_value"]

                if assessed_value is not None:
                    rank = whole_property_rank(fields["tax_unit_code"], assessed_value)
                    if prop_id not in rank_by_prop or rank > rank_by_prop[prop_id]:
                        rank_by_prop[prop_id] = rank
                        assessed_value_by_prop[prop_id] = assessed_value

                unit = (*given, prop_id, fields["tax_unit_code"], fields["tax_unit_name"])
                yield *unit, "", "", None, assessed_value, assessed_value
                # EXEMPTION_AMOUNT_FIELDS names a fixed subset of EntityInfoRow's
                # typed fields; look each one up by its literal key here so mypy
                # still checks it, rather than indexing `fields` with the loop's
                # dynamic `amount_field` string.
                exemption_amounts: dict[str, Decimal | None] = {
                    "hs_amt": fields["hs_amt"],
                    "ov65_amt": fields["ov65_amt"],
                    "dp_amt": fields["dp_amt"],
                }
                verified_total = sum(amount or Decimal(0) for amount in exemption_amounts.values())
                if (
                    assessed_value is None
                    or taxable_value is None
                    or max(Decimal(0), assessed_value - verified_total) != taxable_value
                ):
                    unexplained = "Source net value does not reconcile with verified exemptions"
                    yield *unit, "UNVERIFIED", unexplained, None, None, None
                for amount_field, exemption_code in EXEMPTION_AMOUNT_FIELDS:
                    if amount := exemption_amounts.get(amount_field):
                        yield *unit, exemption_code, "", amount, taxable_value, assessed_value

        with transaction.atomic():
            # county="brazos" is load-bearing here: this table is shared with
            # Harris (wayfinder ticket #9) -- an unscoped delete would also wipe
            # Harris's rows for the same tax_year.
            PropertyJurisdictionExemption.objects.filter(
                tax_year=tax_year, county="brazos"
            ).delete()
            table = PropertyJurisdictionExemption._meta.db_table
            loaded = copy_rows(table, columns, exemptions())
            logger.info(
                "Loaded %s rows into %s (tax_year=%s, county=brazos)", loaded, table, tax_year
            )
            # An account without a value in this file keeps none: APPRAISAL_INFO.TXT gives none.
            with (
                temporary_table(
                    "_whole_property",
                    {"prop_id": "text", "assessed_value": "numeric"},
                    assessed_value_by_prop.items(),
                ),
                connection.cursor() as cursor,
            ):
                cursor.execute(
                    """
                    UPDATE brazos_cad_propertyaccount AS account
                    SET assessed_value = whole.assessed_value
                    FROM _whole_property AS whole
                    WHERE account.prop_id = whole.prop_id AND account.tax_year = %s
                    """,
                    [tax_year],
                )
                logger.info(
                    "Rolled up assessed_value onto %d PropertyAccount rows (tax_year=%s)",
                    cursor.rowcount,
                    tax_year,
                )

        return loaded

    def _load_improvement_detail_attr(self, text_file: Path, tax_year: int) -> int:
        """Load PropertyBuildingCharacteristic (wide, aggregated per
        improvement) and PropertyExtraFeature (long, one row per feature)
        from APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT's attribute-type/value
        pairs. See WIDE_ATTRIBUTE_FIELDS for the type->field routing and
        _parse_bathrooms for "Plumbing"'s special-cased free-text parsing.
        """
        # (prop_id, imp_id) -> partial field dict. First occurrence of a
        # given field wins (see PropertyBuildingCharacteristic docstring).
        wide_fields: dict[tuple[str, str], dict[str, object]] = {}
        unparseable_bathrooms = 0

        def features() -> Iterator[dict[str, Any]]:
            """The rows that are features. The others are collected or counted on the way."""
            nonlocal unparseable_bathrooms
            for fields in self._iter_year_matched_records(
                IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, text_file, tax_year
            ):
                key = (fields["prop_id"], fields["imp_id"])
                attribute_type = fields.pop("attribute_type")
                attribute_value = fields.pop("attribute_value")

                if attribute_type == "Plumbing":
                    bathrooms, half_baths = _parse_bathrooms(attribute_value)
                    if bathrooms is None:
                        unparseable_bathrooms += 1
                        continue
                    row = wide_fields.setdefault(key, {})
                    row.setdefault("bathrooms", bathrooms)
                    row.setdefault("half_baths", half_baths)
                    continue

                model_field = WIDE_ATTRIBUTE_FIELDS.get(attribute_type)
                if model_field is not None:
                    row = wide_fields.setdefault(key, {})
                    if model_field not in row:
                        value = attribute_value
                        if model_field in ("bedrooms", "room_count"):
                            value = _attr_int_or_none(attribute_value)
                        if value is not None and value != "":
                            row[model_field] = value
                    continue

                yield {**fields, "feature_type": attribute_type, "feature_value": attribute_value}

        with transaction.atomic():
            extra_features = replace_year(
                PropertyExtraFeature,
                (),
                features(),
                tax_year=tax_year,
                source_file=text_file.name,
                log=logger,
            )
            if unparseable_bathrooms:
                logger.warning(
                    "%s: %d 'Plumbing' values didn't match any known format and were left null",
                    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename,
                    unparseable_bathrooms,
                )
            characteristics = replace_year(
                PropertyBuildingCharacteristic,
                (),
                (
                    {"prop_id": prop_id, "imp_id": imp_id, **row}
                    for (prop_id, imp_id), row in wide_fields.items()
                ),
                tax_year=tax_year,
                source_file=text_file.name,
                log=logger,
            )
        return characteristics + extra_features

    def _ingest_all(self, text_files: dict[str, Path], tax_year: int) -> dict[str, int]:
        special_loaders: dict[PacsFileDescription, Callable[[Path, int], int]] = {
            IMPROVEMENT_DETAIL_DESCRIPTION: self._load_improvement_detail,
            ENTITY_INFO_DESCRIPTION: self._load_entity_info,
            IMPROVEMENT_DETAIL_ATTR_DESCRIPTION: self._load_improvement_detail_attr,
        }
        results: dict[str, int] = {}
        for description in CAD_LOAD_ORDER:
            text_file = text_files[description.filename]
            if description in self._PLAIN_LOAD_MODELS:
                results[description.filename] = self._load_file(description, text_file, tax_year)
            else:
                results[description.filename] = special_loaders[description](text_file, tax_year)
        return results

    def prepare(self, options: RefreshOptions) -> StagePreparation:
        """Stage the certified source without changing database rows.

        Requires an active ``county_writer(operation)`` reservation because it resolves working
        directories via ``working_source_root``.
        """
        download_dir = working_source_root(Path(settings.BCAD_DOWNLOAD_DIR))
        extract_root = working_source_root(Path(settings.BCAD_EXTRACT_DIR), extracted=True)

        url: str | None = None
        if options.skip_download:
            source_year = select_offline_source_year(
                CERTIFIED_PAGE, options.tax_year, download_dir, extract_root
            )
            if source_year is None:
                raise CommandError(
                    "Cannot determine the certified source year; use --year when --skip-download "
                    "is set."
                )
        else:
            url, source_year = self._choose_export(options.tax_year)
            if not source_year:
                raise CommandError(
                    "Could not determine a tax year for any certified export at "
                    f"{BCAD_PORTAL_URL}. The portal layout may have changed."
                )

        target_year = options.tax_year or source_year
        if options.tax_year and options.tax_year != source_year:
            self.stdout.write(
                self.style.WARNING(
                    f"Requested year {options.tax_year} differs from certified source year "
                    f"{source_year}."
                )
            )

        extract_dir = extract_root / str(source_year)
        chosen = choose_archive(
            CERTIFIED_PAGE,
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
                "Remove --skip-download or pass --year for an archive already on disk."
            )
        if chosen.warning is not None:
            self.stdout.write(self.style.WARNING(chosen.warning))

        if options.dry_run:
            if not options.skip_extract:
                self.stdout.write(f"[dry-run] would extract {archive} -> {extract_dir}")
            text_files = {}
        else:
            if not options.skip_extract:
                self._extract(archive, extract_dir, dry_run=False)
            text_files = self._resolve_text_files(extract_dir)
            if not text_files:
                raise CommandError(
                    f"No APPRAISAL_*.TXT files found under {extract_dir}. Did extraction succeed?"
                )

        return StagePreparation(
            name=self.name,
            source_year=source_year,
            target_year=target_year,
            payload=CadStagePayload(
                text_files=text_files,
                extract_dir=extract_dir,
                archive=archive,
                source_url=chosen.url,
            ),
            cleanup_paths=(extract_dir,),
        )

    def inspect(self, preparation: StagePreparation, operation: ImportOperation) -> StageResult:
        """Inspect and record evidence for prepared CAD inputs without persisting."""
        return inspect_cad(operation, preparation)

    def persist(self, preparation: StagePreparation) -> StageResult:
        """Replace the target year's certified rows inside the caller's transaction."""
        payload = preparation.payload
        if not isinstance(payload, CadStagePayload):
            raise TypeError("CAD stage received a preparation from another adapter")

        results = self._ingest_all(
            payload.text_files,
            preparation.target_year,
        )
        self.stdout.write(self.style.SUCCESS("CAD ingest complete:"))
        for filename, count in results.items():
            self.stdout.write(f"  {filename}: {count} rows")
        return StageResult(name=self.name, metrics=results)


#: Names a field of a parsed row whose number the load stores and its column cannot hold.
_TooLargeCheck = Callable[[Mapping[str, Any]], str | None]


def _too_large_check(description: PacsFileDescription) -> _TooLargeCheck:
    """The check for the rows of one file, which must get them in the order of the file.

    A number that the load does not store never fails it.
    """
    if description is ENTITY_INFO_DESCRIPTION:
        return _entity_check()
    if description is IMPROVEMENT_DETAIL_ATTR_DESCRIPTION:
        return _attribute_check()
    if description is IMPROVEMENT_DETAIL_DESCRIPTION:
        return _plain_check(description, PropertyImprovementDetail)
    return _plain_check(description, CadRefreshStage._PLAIN_LOAD_MODELS[description])


def _plain_check(description: PacsFileDescription, model: type[models.Model]) -> _TooLargeCheck:
    """For a file whose parsed fields are stored under their own names in ``model``."""
    limits = limits_by_column(model)
    del limits["tax_year"]  # Already the year of the import, by the key and year check.
    columns = [(name, limits[name]) for name in _parsed_names(description) if name in limits]

    def check(fields: Mapping[str, Any]) -> str | None:
        for name, column_limits in columns:
            if not fits_column(fields[name], column_limits):
                return name
        return None

    return check


def _entity_check() -> _TooLargeCheck:
    """Follows ``_load_entity_info``: only a row with an exemption stores its taxable value."""
    limits = limits_by_column(PropertyJurisdictionExemption)

    def check(fields: Mapping[str, Any]) -> str | None:
        # PropertyAccount.assessed_value, which gets this number too, has the same size.
        if not fits_column(fields["assessed_value"], limits["assessed_value"]):
            return "assessed_value"
        has_exemption = False
        for name, _ in EXEMPTION_AMOUNT_FIELDS:
            if amount := fields[name]:
                has_exemption = True
                if not fits_column(amount, limits["exemption_amount"]):
                    return name
        if has_exemption and not fits_column(fields["taxable_value"], limits["taxable_value"]):
            return "taxable_value"
        return None

    return check


def _attribute_check() -> _TooLargeCheck:
    """Follows ``_load_improvement_detail_attr``: an improvement keeps its first readable value
    of each column, and only an extra feature stores its ``detail_seq``."""
    limits = limits_by_column(PropertyBuildingCharacteristic)
    feature_limits = limits_by_column(PropertyExtraFeature)
    kept: set[tuple[str, str, str]] = set()

    def check(fields: Mapping[str, Any]) -> str | None:
        attribute_type = fields["attribute_type"]
        if attribute_type == "Plumbing":
            column = "bathrooms"
        elif attribute_type in WIDE_ATTRIBUTE_FIELDS:
            column = WIDE_ATTRIBUTE_FIELDS[attribute_type]
            if column not in limits:
                return None
        else:
            fits = fits_column(fields["detail_seq"], feature_limits["detail_seq"])
            return None if fits else "detail_seq"

        key = (fields["prop_id"], fields["imp_id"], column)
        if key in kept:
            return None
        number: Decimal | int | None
        if column == "bathrooms":
            # The half baths always fit: the ten characters of the value leave them eight digits.
            number, _ = _parse_bathrooms(fields["attribute_value"])
        else:
            number = _attr_int_or_none(fields["attribute_value"])
        if number is None:
            return None
        kept.add(key)
        return None if fits_column(number, limits[column]) else "attribute_value"

    return check


def _inspect_as_read(
    description: PacsFileDescription, text_file: Path, tax_year: int
) -> tuple[int, int]:
    """Check a file whose rows are stored as they are read, with the Rust reader.

    Returns the number of its records and of the copies among them.
    """
    limits = limits_by_column(CadRefreshStage._PLAIN_LOAD_MODELS[description])
    del limits["tax_year"]  # Already the year of the import, by the check of the year.
    names = [spec.name for spec in description.layout]
    reader = open_pacs_reader(
        text_file,
        description.layout,
        key=description.identity_key,
        required=description.required_fields,
        expected={"tax_year": tax_year},
        digits={"prop_id": 12},
        limits={name: limits[name] for name in names if name in limits},
    )
    for batch in reader:
        if batch.problems:
            raise CommandError(
                _refusal(description.filename, batch.problems[0], reader.record_length)
            )
    if not reader.records:
        raise CommandError(
            f"CAD preflight failed PACS key/year integrity for {description.filename}."
        )
    return reader.records, reader.duplicates


def _refusal(filename: str, problem: PacsProblem, record_length: int) -> str:
    """Why the first problem of a file refuses it."""
    match problem.kind:
        case "length":
            return (
                f"CAD preflight failed PACS record length for {filename}, line {problem.line}: "
                f"{problem.value:,} characters, but the file's records have {record_length:,}."
            )
        case "short" | "unexpected" | "blank":
            return f"CAD preflight failed PACS key/year integrity for {filename}."
        case "digits":
            return f"Invalid canonical property key in {filename}, row {problem.record}."
        case "conflict":
            return f"Conflicting canonical key in {filename}, row {problem.record}."
    return f"Malformed numeric {problem.field} in {filename}, row {problem.record}."


def inspect_cad(operation: ImportOperation, preparation: StagePreparation) -> StageResult:
    """Retain, preflight, and inspect the selected CAD inputs in one pass per file."""
    payload = preparation.payload
    if not isinstance(payload, CadStagePayload):
        raise CommandError("A validated CAD preview requires inspectable PACS files.")
    retain_sources(
        operation,
        preparation,
        [
            payload.text_files[description.filename]
            # Load order: recorded sources, warnings and replay messages follow it (ADR-0024).
            for description in CAD_LOAD_ORDER
            if description.filename in payload.text_files
        ],
    )
    expected_filenames = {description.filename for description in PACS_FILE_DESCRIPTIONS}
    missing = sorted(expected_filenames - set(payload.text_files))
    if missing:
        raise CommandError("CAD preflight missing required PACS files: " + ", ".join(missing))

    counts = {}
    duplicates = {}
    for description in PACS_FILE_DESCRIPTIONS:
        filename = description.filename
        if description is LAND_DETAIL_DESCRIPTION:
            counts[filename], duplicates[filename] = _inspect_as_read(
                description, payload.text_files[filename], preparation.target_year
            )
            continue
        whole_numbers = pacs.whole_number_fields(description.layout)
        too_large = _too_large_check(description)
        seen = {}
        count = duplicate = 0
        for number, record in enumerate(iter_pacs_records(payload.text_files[filename]), 1):
            line = record.text
            if not record.is_whole:
                raise CommandError(
                    f"CAD preflight failed PACS record length for {filename}, line "
                    f"{record.line_number}: {len(line):,} characters, but the file's records "
                    f"have {record.record_length:,}."
                )
            if description is INFO_DESCRIPTION and predates_circuit_breaker(len(line)):
                raise CommandError(
                    "This certified export predates the circuit-breaker cap field: the records "
                    f"in {filename} have {len(line):,} characters and end before it. "
                    "Property data can be loaded only from the 2024 export or a later one."
                )
            if len(line) < description.minimum_length:
                raise CommandError(f"CAD preflight failed PACS key/year integrity for {filename}.")
            try:
                fields = description.parse_fn(line)
            except (TypeError, ValueError) as exc:
                raise CommandError(
                    f"CAD preflight failed PACS key/year integrity for {filename}."
                ) from exc
            if fields.get("tax_year") != preparation.target_year or any(
                not fields.get(key) for key in description.required_fields
            ):
                raise CommandError(f"CAD preflight failed PACS key/year integrity for {filename}.")
            prop_id = fields["prop_id"]
            if not prop_id.isdigit() or len(prop_id) != 12:
                raise CommandError(f"Invalid canonical property key in {filename}, row {number}.")
            malformed = pacs.malformed_numeric_fields(
                line, description.layout
            ) or pacs.malformed_whole_numbers(line, whole_numbers)
            refused = malformed[0] if malformed else too_large(fields)
            if refused:
                raise CommandError(f"Malformed numeric {refused} in {filename}, row {number}.")
            key = tuple(fields[name] for name in description.identity_key)
            fingerprint = pacs.row_fingerprint(fields)
            if key in seen:
                if seen[key] != fingerprint:
                    raise CommandError(f"Conflicting canonical key in {filename}, row {number}.")
                duplicate += 1
            else:
                seen[key] = fingerprint
            count += 1
        if not count:
            raise CommandError(f"CAD preflight failed PACS key/year integrity for {filename}.")
        counts[filename] = count
        duplicates[filename] = duplicate
    operation.evidence["cad_inspection"] = {
        "records_by_file": counts,
        "duplicates_by_file": duplicates,
    }
    return StageResult(name="cad", metrics=counts)
