"""Certified CAD source stage for a Brazoria annual property refresh.

Pipeline:
  1. Resolve BCAD's public downloads page and pCloud folders to locate the full
     certified roll for --year (the latest one when --year is omitted). Refuse an
     ambiguous choice when a year has more than one full roll.
  2. Stream-download the archive into BRAZORIA_DOWNLOAD_DIR. Without --force, a
     zip already there is used instead, with a warning unless BCAD's file is
     known to have the same size.
  3. Extract the archive to BRAZORIA_EXTRACT_DIR/<year>/ and locate the real
     (timestamp-prefixed) APPRAISAL_*.TXT files.
  4. Parse each fixed-width .TXT file (see counties/brazoria/parsers/pacs.py for the
     verified field layout) and load it via Django ORM bulk_create, scoped to
     (and replacing) only that tax_year's existing rows. Row volumes here
     (well under 300k per file) don't need raw COPY.

Only fields with reliable evidence from a real export are ingested — see
counties/brazoria/models.py and counties/brazoria/parsers/pacs.py docstrings for exactly
which fields are and aren't populated. On PropertyAccount, the property's street address,
city and ZIP, the certified market, land and improvement values and the two cap amounts
come from APPRAISAL_INFO.TXT, assessed_value comes from APPRAISAL_ENTITY_INFO.TXT, and
state_class is left to the GIS stage. APPRAISAL_ENTITY.TXT isn't ingested at all, since
it's an id/code lookup, not an entity master.

APPRAISAL_ENTITY_INFO.TXT is ingested into counties.common.tax_models.PropertyJurisdictionExemption
(county="brazoria") -- NOT a brazoria_cad model. That table is shared with Harris
(see shared tax models): counties.common.tax_impact.calculate_tax_impact() is reused
verbatim across counties once its three backing tables (TaxUnitRate,
PropertyJurisdictionExemption, AssessmentHistory) carry a matching county's
rows. Deletes here are always scoped by county="brazoria" to avoid touching
Harris's rows in the same tables.

IMPORTANT ordering dependency: this stage's APPRAISAL_INFO.TXT step does a
full delete-then-recreate of ALL PropertyAccount rows for --year (see
_load_file). Parcel-layer enrichment must therefore run afterward. For a
normal current-year refresh, use ``refresh_brazoria_annual`` instead: it
prepares the certified roll and the current parcel layer, publishes both
stages in one transaction, and cleans extraction output only after that
transaction succeeds. This low-level command is a targeted CAD source
recovery adapter; after using it, run ``load_brazoria_gis --year YYYY``
before relying on location fields.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, TypeVar, cast

from django.conf import settings
from django.core.management.base import CommandError
from django.db import models

from counties.brazoria.column_limits import fits_column, limits_by_column
from counties.brazoria.models import (
    PropertyAccount,
    PropertyBuildingCharacteristic,
    PropertyExtraFeature,
    PropertyImprovement,
    PropertyImprovementDetail,
    PropertyLand,
)
from counties.brazoria.parsers import pacs
from counties.brazoria.parsers.pacs import (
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
    predates_circuit_breaker,
    row_fingerprint,
)
from counties.brazoria.portal import (
    DOWNLOAD_PAGE_URL,
    ChosenArchive,
    certified_archive_name,
    extract_zip,
    fetch_page,
    fetch_pcloud_file,
    offered_certified_rolls,
    resolve_timestamped_file,
    select_certified_roll,
    select_offline_source_year,
)
from counties.brazoria.source_validation import retain_sources
from counties.brazoria.stage_contract import (
    CadStagePayload,
    RefreshOptions,
    StagePreparation,
    StageResult,
)
from counties.brazoria.stage_reporting import SilentStageReporter, StageReporter
from counties.brazoria.tax_units import whole_property_rank
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

logger = logging.getLogger("brazoria_cad")

_Record = TypeVar("_Record", bound=Mapping[str, object])


# Only these three exemption-amount fields are ingested; unverified exemption
# fields stay unavailable. Order controls exemption_code assignment.
EXEMPTION_AMOUNT_FIELDS: tuple[tuple[str, str], ...] = (
    ("hs_amt", "HS"),
    ("ov65_amt", "OV65"),
    ("dp_amt", "DP"),
)

# APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT's attribute_type -> the single
# PropertyBuildingCharacteristic field it maps to. "Plumbing" is handled
# separately (parses into bathrooms + half_baths, not a plain pass-through).
# Of the other types, only those in FEATURE_ATTRIBUTE_TYPES are stored, one
# PropertyExtraFeature row each. Those in IGNORED_ATTRIBUTE_TYPES are not
# stored. Any further type is not stored either and is named, with its number of
# rows, in a warning on the Import operation.
WIDE_ATTRIBUTE_FIELDS: dict[str, str] = {
    "Number of Bedrooms": "bedrooms",
    "Number of Rooms": "room_count",
    "Exterior Wall": "exterior_wall",
    "Foundation": "foundation",
    "Roof Covering": "roof_covering",
    "Roof Style": "roof_covering",
    "Heating/Cooling": "heating_cooling",
    "Heating": "heating_cooling",
    "Cooling": "heating_cooling",
    "Interior Finish": "interior_finish",
    "Construction Style": "construction_style",
    "Flooring": "flooring",
}

# Exact names, in BCAD's spelling. A name is a feature only if an owner would
# recognise it as a thing that the home has.
FEATURE_ATTRIBUTE_TYPES = frozenset(
    {
        "Fireplace",
        "Generator",
        "Elevator",
        "Elevators Commercial",
        "BALCONY",
        "Dock",
        "Built-ins",
    }
)

# Valuation factors, commercial construction, and utility and paving rows that
# hold size bands such as "11-20" ("PATIOS AND WALKS" rows are not patios).
IGNORED_ATTRIBUTE_TYPES = frozenset(
    {
        "Factor 1",
        "Factor 2",
        "Factor 3",
        "Shape Factor",
        "GRADING FACTOR",
        "Class",
        "Expected Life",
        "Occupancy Percent",
        "Exterior Walls Commercial",
        "Heating, Cooling, & Venti",
        "Sprinklers Commercial",
        "Sprinkler System",
        "Miscellaneous Commerical",
        "Mezzanines",
        "Ceiling",
        "ENGINEERING",
        "WATER",
        "SEWER",
        "GAS",
        "ELECTRICAL",
        "Electrical",
        "STREET PAVING",
        "PATIOS AND WALKS",
    }
)

# "Plumbing" attribute values are messy real-world free text -- matched
# against real 2025 export data (43,495 rows, 35 distinct value shapes,
# these patterns cover 43,485/43,495 = 99.98%). Order matters: fraction-style
# ("2 1/2") must be checked before plain slash ("2/1") since both use "/".
_BATHROOM_FRACTION_RE = re.compile(r"^(\d+)[\s,-]+1/2\s*(?:EA)?$", re.IGNORECASE)
_BATHROOM_DECIMAL_RE = re.compile(r"^(\d+)\.5$")
_BATHROOM_SLASH_RE = re.compile(r"^(\d+)[/\\](\d+)$")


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
    # Brazoria's Plumbing values are PACS codes (e.g. "10", "8"), not counts;
    # leave a code unparsed rather than presenting it as a bath count.
    return None, None


def _exemption_amounts(fields: EntityInfoRow) -> dict[str, Decimal | None]:
    values = cast(dict[str, Decimal | None], fields)
    return {name: values[name] for name, _ in EXEMPTION_AMOUNT_FIELDS}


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


def _unknown_types_warning(counts: Mapping[str, int]) -> str:
    named = ", ".join(f"{name or '(blank)'} ({count})" for name, count in sorted(counts.items()))
    return (
        f"Attribute types in {IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} that this import "
        f"does not know were not stored: {named}."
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


def _replace_year(model, instances: list, tax_year: int) -> None:
    model.objects.filter(tax_year=tax_year).delete()
    model.objects.bulk_create(instances, batch_size=5000)
    logger.info(
        "Loaded %s rows into %s (tax_year=%s)",
        len(instances),
        model._meta.db_table,
        tax_year,
    )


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
        self.unparseable_bathrooms = 0
        self.unparseable_numeric_attributes = 0

    @property
    def stdout(self):
        return self._reporter.stdout

    @property
    def style(self):
        return self._reporter.style

    # ------------------------------------------------------------------ choose

    def _choose_export(self, year: int | None):
        """Return (PCloudFile, year) for the full certified roll BCAD lists."""
        page = fetch_page(DOWNLOAD_PAGE_URL)
        rolls = offered_certified_rolls(page, DOWNLOAD_PAGE_URL)
        return select_certified_roll(rolls, year, log=self.stdout.write)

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
        model = self._PLAIN_LOAD_MODELS[description]
        instances = []
        for fields in self._iter_year_matched_records(description, text_file, tax_year):
            fields["tax_year"] = tax_year
            fields["source_file"] = text_file.name
            instances.append(model(**fields))

        # Scoped to this tax_year (not a blind TRUNCATE) so re-running for one
        # year doesn't destroy other years' already-loaded data.
        _replace_year(model, instances, tax_year)
        return len(instances)

    def _load_improvement_detail(self, text_file: Path, tax_year: int) -> int:
        """Load improvement details and roll certified building facts onto accounts.

        Living area is the sum of MAIN AREA detail rows, while year built and
        quality class come from the dominant main-area row. The parcel layer is
        not a source for these certified-year facts.
        """
        instances = []
        rollup_best_value: dict[tuple[str, str], Decimal] = {}
        rollup_year_built: dict[tuple[str, str], int] = {}
        living_area_by_prop: dict[str, Decimal] = {}
        main_best: dict[str, tuple[Decimal, int | None, str]] = {}

        for fields in self._iter_year_matched_records(
            IMPROVEMENT_DETAIL_DESCRIPTION, text_file, tax_year
        ):
            year_built = fields.pop("year_built", None)
            prop_id = fields["prop_id"]
            imp_id = fields["imp_id"]
            description = (fields.get("detail_description") or "").upper()
            detail_value = fields.get("detail_value") or Decimal("0")
            key = (prop_id, imp_id)
            if year_built is not None and (
                key not in rollup_best_value or detail_value > rollup_best_value[key]
            ):
                rollup_best_value[key] = detail_value
                rollup_year_built[key] = year_built
            if description.startswith("MAIN AREA"):
                quantity = fields.get("detail_quantity")
                if quantity is not None:
                    living_area_by_prop[prop_id] = (
                        living_area_by_prop.get(prop_id, Decimal(0)) + quantity
                    )
                class_code = fields.get("detail_class_code") or ""
                if prop_id not in main_best or detail_value > main_best[prop_id][0]:
                    main_best[prop_id] = (detail_value, year_built, class_code)
            fields["tax_year"] = tax_year
            fields["source_file"] = text_file.name
            instances.append(PropertyImprovementDetail(**fields))

        _replace_year(PropertyImprovementDetail, instances, tax_year)

        if rollup_year_built:
            improvements = [
                improvement
                for improvement in PropertyImprovement.objects.filter(
                    tax_year=tax_year, imp_id__in={imp_id for _, imp_id in rollup_year_built}
                )
                if (improvement.prop_id, improvement.imp_id) in rollup_year_built
            ]
            for improvement in improvements:
                improvement.year_built = rollup_year_built[
                    (improvement.prop_id, improvement.imp_id)
                ]
            PropertyImprovement.objects.bulk_update(improvements, ["year_built"], batch_size=5000)
            logger.info("Rolled up year_built onto %d PropertyImprovement rows", len(improvements))

        prop_ids = set(living_area_by_prop) | set(main_best)
        if prop_ids:
            accounts = list(PropertyAccount.objects.filter(tax_year=tax_year, prop_id__in=prop_ids))
            for account in accounts:
                if account.prop_id in living_area_by_prop:
                    account.living_area = living_area_by_prop[account.prop_id]
                best = main_best.get(account.prop_id)
                if best is not None:
                    _, best_year_built, best_class = best
                    if best_year_built is not None:
                        account.year_built = best_year_built
                    if best_class:
                        account.class_code = best_class
            PropertyAccount.objects.bulk_update(
                accounts, ["living_area", "year_built", "class_code"], batch_size=5000
            )
            logger.info("Rolled up building facts onto %d PropertyAccount rows", len(accounts))

        return len(instances)

    def _load_entity_info(self, text_file: Path, tax_year: int) -> int:
        """Load PropertyJurisdictionExemption rows (shared with Harris, see
        shared tax models) from APPRAISAL_ENTITY_INFO.TXT, and roll up
        each property's assessed_value onto PropertyAccount.

        One source line = one (property, taxing entity) association. Always
        emits a "base" row (exemption_code="") carrying that entity's
        gross assessed value -- this is what tells tax_impact.py the
        property owes tax to this entity at all, matching how a property
        with no exemption on a given unit is still represented by Harris's
        own import_jur_exemptions data (see data/tests/test_tax_impact.py).
        Plus one additional row per non-zero exemption amount field.

        The assessed_value rollup exists because PropertyAccount.assessed_value
        is NOT sourced from the parcel layer: the parcel layer's dollar values are
        rolling current values, while this file's assessed_val is the certified
        year's value. A taxing unit that covers
        only part of a property has only that part's value, so the figure comes
        from the row that covers the whole property (``whole_property_rank``).
        """
        instances: list[PropertyJurisdictionExemption] = []
        assessed_value_by_prop: dict[str, Decimal] = {}
        rank_by_prop: dict[str, tuple[bool, int, Decimal]] = {}

        for record in self._iter_year_matched_records(ENTITY_INFO_DESCRIPTION, text_file, tax_year):
            fields = cast(EntityInfoRow, record)

            prop_id = fields["prop_id"]
            tax_unit_code = fields["tax_unit_code"]
            tax_unit_name = fields["tax_unit_name"]
            taxable_value = fields["taxable_value"]
            assessed_value = fields["assessed_value"]

            if assessed_value is not None:
                rank = whole_property_rank(tax_unit_code, assessed_value)
                if prop_id not in rank_by_prop or rank > rank_by_prop[prop_id]:
                    rank_by_prop[prop_id] = rank
                    assessed_value_by_prop[prop_id] = assessed_value

            instances.append(
                PropertyJurisdictionExemption(
                    account_number=prop_id,
                    tax_year=tax_year,
                    county="brazoria",
                    tax_unit_code=tax_unit_code,
                    tax_unit_name=tax_unit_name,
                    exemption_code="",
                    taxable_value=assessed_value,
                    assessed_value=assessed_value,
                    source=text_file.name,
                )
            )
            # EXEMPTION_AMOUNT_FIELDS names a fixed subset of EntityInfoRow's
            # typed fields; look each one up by its literal key here so mypy
            # still checks it, rather than indexing `fields` with the loop's
            # dynamic `amount_field` string.
            exemption_amounts = _exemption_amounts(fields)
            verified_total = sum(amount or Decimal(0) for amount in exemption_amounts.values())
            if (
                assessed_value is None
                or taxable_value is None
                or max(Decimal(0), assessed_value - verified_total) != taxable_value
            ):
                instances.append(
                    PropertyJurisdictionExemption(
                        account_number=prop_id,
                        tax_year=tax_year,
                        county="brazoria",
                        tax_unit_code=tax_unit_code,
                        tax_unit_name=tax_unit_name,
                        exemption_code="UNVERIFIED",
                        exemption_description=(
                            "Source net value does not reconcile with verified exemptions"
                        ),
                        source=text_file.name,
                    )
                )
            for amount_field, exemption_code in EXEMPTION_AMOUNT_FIELDS:
                amount = exemption_amounts.get(amount_field)
                if not amount:
                    continue
                instances.append(
                    PropertyJurisdictionExemption(
                        account_number=prop_id,
                        tax_year=tax_year,
                        county="brazoria",
                        tax_unit_code=tax_unit_code,
                        tax_unit_name=tax_unit_name,
                        exemption_code=exemption_code,
                        exemption_amount=amount,
                        taxable_value=taxable_value,
                        assessed_value=assessed_value,
                        source=text_file.name,
                    )
                )

        # Use the whole-property row's assessed value (post-agricultural deduction)
        # on every base row so partial units compare below the whole property.
        for instance in instances:
            whole = assessed_value_by_prop.get(instance.account_number)
            if whole is not None and (
                instance.taxable_value is None or whole >= instance.taxable_value
            ):
                instance.assessed_value = whole

        # county="brazoria" is load-bearing here: this table is shared with
        # Harris  -- an unscoped delete would also wipe
        # Harris's rows for the same tax_year.
        PropertyJurisdictionExemption.objects.filter(tax_year=tax_year, county="brazoria").delete()
        PropertyJurisdictionExemption.objects.bulk_create(instances, batch_size=5000)
        logger.info(
            "Loaded %s rows into %s (tax_year=%s, county=brazoria)",
            len(instances),
            PropertyJurisdictionExemption._meta.db_table,
            tax_year,
        )

        accounts = list(PropertyAccount.objects.filter(tax_year=tax_year))
        for account in accounts:
            account.assessed_value = assessed_value_by_prop.get(account.prop_id)
        PropertyAccount.objects.bulk_update(accounts, ["assessed_value"], batch_size=200)
        logger.info(
            "Rolled up assessed_value onto %d PropertyAccount rows (tax_year=%s)",
            len(accounts),
            tax_year,
        )

        return len(instances)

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
        extra_features: list[PropertyExtraFeature] = []
        unparseable_bathrooms = 0
        unparseable_numeric = 0
        unknown_types: Counter[str] = Counter()

        for fields in self._iter_year_matched_records(
            IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, text_file, tax_year
        ):
            prop_id = fields["prop_id"]
            imp_id = fields["imp_id"]
            detail_seq = fields["detail_seq"]
            attribute_type = fields["attribute_type"]
            attribute_value = fields["attribute_value"]

            if attribute_type == "Plumbing":
                bathrooms, half_baths = _parse_bathrooms(attribute_value)
                if bathrooms is None:
                    unparseable_bathrooms += 1
                    continue
                key = (prop_id, imp_id)
                row = wide_fields.setdefault(key, {})
                row.setdefault("bathrooms", bathrooms)
                row.setdefault("half_baths", half_baths)
                continue

            model_field = WIDE_ATTRIBUTE_FIELDS.get(attribute_type)
            if model_field is not None:
                key = (prop_id, imp_id)
                row = wide_fields.setdefault(key, {})
                if model_field not in row:
                    value = attribute_value
                    if model_field in ("bedrooms", "room_count"):
                        value = _attr_int_or_none(attribute_value)
                        if value is None and attribute_value.strip():
                            unparseable_numeric += 1
                    if value is not None and value != "":
                        row[model_field] = value
                continue

            if attribute_type not in FEATURE_ATTRIBUTE_TYPES:
                if attribute_type not in IGNORED_ATTRIBUTE_TYPES:
                    unknown_types[attribute_type] += 1
                continue

            extra_features.append(
                PropertyExtraFeature(
                    prop_id=prop_id,
                    imp_id=imp_id,
                    tax_year=tax_year,
                    detail_seq=detail_seq,
                    feature_type=attribute_type,
                    feature_value=attribute_value,
                    source_file=text_file.name,
                )
            )

        self.unparseable_bathrooms = unparseable_bathrooms
        self.unparseable_numeric_attributes = unparseable_numeric
        self.unknown_attribute_types = unknown_types
        if unparseable_bathrooms:
            logger.warning(
                "%s: %d 'Plumbing' values didn't match any known format and were left null",
                IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename,
                unparseable_bathrooms,
            )
        if unparseable_numeric:
            logger.warning(
                "%s: %d numeric building attribute values could not be parsed and were left null",
                IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename,
                unparseable_numeric,
            )

        characteristics = [
            PropertyBuildingCharacteristic(
                prop_id=prop_id,
                imp_id=imp_id,
                tax_year=tax_year,
                source_file=text_file.name,
                **row,
            )
            for (prop_id, imp_id), row in wide_fields.items()
        ]

        PropertyBuildingCharacteristic.objects.filter(tax_year=tax_year).delete()
        PropertyBuildingCharacteristic.objects.bulk_create(characteristics, batch_size=5000)
        PropertyExtraFeature.objects.filter(tax_year=tax_year).delete()
        PropertyExtraFeature.objects.bulk_create(extra_features, batch_size=5000)

        logger.info(
            "Loaded %s rows into %s and %s rows into %s (tax_year=%s)",
            len(characteristics),
            PropertyBuildingCharacteristic._meta.db_table,
            len(extra_features),
            PropertyExtraFeature._meta.db_table,
            tax_year,
        )
        return len(characteristics) + len(extra_features)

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
        """Stage the certified source without changing database rows."""
        download_dir = working_source_root(Path(settings.BRAZORIA_DOWNLOAD_DIR))
        extract_root = working_source_root(Path(settings.BRAZORIA_EXTRACT_DIR), extracted=True)

        source_file = None
        url: str | None = None
        existing_archive = (
            download_dir / certified_archive_name(options.tax_year)
            if options.tax_year is not None
            else None
        )
        use_existing = bool(
            options.tax_year is not None
            and not options.force
            and existing_archive is not None
            and existing_archive.exists()
            and existing_archive.stat().st_size > 0
        )
        if options.skip_download:
            source_year = select_offline_source_year(options.tax_year, download_dir, extract_root)
            if source_year is None:
                raise CommandError(
                    "No retained certified archive or extracted files were found for "
                    "--skip-download. Drop --skip-download to fetch from BCAD, or place the "
                    "archive under the Brazoria downloads directory."
                )
        elif use_existing:
            source_year = options.tax_year or 0
        else:
            source_file, source_year = self._choose_export(options.tax_year)
            if not source_year:
                raise CommandError(
                    "Could not determine a tax year for any certified export at "
                    f"{DOWNLOAD_PAGE_URL}. The portal layout may have changed."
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
        archive = download_dir / certified_archive_name(source_year)
        if source_file is not None:
            chosen = fetch_pcloud_file(
                source_file,
                archive,
                force=options.force,
                dry_run=options.dry_run,
                log=self.stdout.write,
            )
            url = chosen.url
        else:
            chosen = ChosenArchive(
                archive, "", warn_of_newer_version(archive) if archive.exists() else None
            )
        if options.skip_download and not options.skip_extract and not archive.exists():
            raise CommandError(
                f"--skip-download set but archive not found: {archive}. "
                "Remove --skip-download to download it, or place the archive there."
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
                source_url=url or "",
            ),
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
        warnings: list[str] = []
        if self.unparseable_bathrooms:
            results["unparseable_bathrooms"] = self.unparseable_bathrooms
            warnings.append(
                f"{self.unparseable_bathrooms} 'Plumbing' values in "
                f"{IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} were PACS codes or "
                "unparseable and were left null."
            )
        if self.unparseable_numeric_attributes:
            results["unparseable_numeric_attributes"] = self.unparseable_numeric_attributes
            warnings.append(
                f"{self.unparseable_numeric_attributes} numeric building attribute values in "
                f"{IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename} could not be parsed and "
                "were left null."
            )
        if self.unknown_attribute_types:
            # No metric: the candidate's evidence keys stay as they are (ADR-0024).
            warnings.append(_unknown_types_warning(self.unknown_attribute_types))
        self.stdout.write(self.style.SUCCESS("CAD ingest complete:"))
        for filename, count in results.items():
            self.stdout.write(f"  {filename}: {count} rows")
        return StageResult(name=self.name, metrics=results, warnings=tuple(warnings))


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
    parsed_names = description.parse_fn(" " * description.minimum_length)
    columns = [(name, limits[name]) for name in parsed_names if name in limits]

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
        elif attribute_type in FEATURE_ATTRIBUTE_TYPES:
            fits = fits_column(fields["detail_seq"], feature_limits["detail_seq"])
            return None if fits else "detail_seq"
        else:
            return None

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
