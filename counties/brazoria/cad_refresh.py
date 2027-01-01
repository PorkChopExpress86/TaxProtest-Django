"""Certified CAD source stage for a Brazoria annual property refresh.

Pipeline:
  1. Resolve BCAD's public downloads page and pCloud folders to locate the full
     certified roll for --year (the latest one when --year is omitted). Refuse an
     ambiguous choice when a year has more than one full roll.
  2. Stream-download the archive into BRAZORIA_DOWNLOAD_DIR. Without --force, a
     zip already there is used instead, with a warning when it is not the file
     BCAD offers now. A zip that was not downloaded is compared by its size.
  3. Extract the archive to BRAZORIA_EXTRACT_DIR/<year>/ and locate the real
     (timestamp-prefixed) APPRAISAL_*.TXT files.
  4. Parse each fixed-width .TXT file (see counties/brazoria/parsers/pacs.py for the
     verified field layout) and write its rows with COPY, scoped to (and replacing)
     only that tax_year's existing rows.

Only fields with reliable evidence from an export of this format are ingested — see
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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, TypeVar, cast

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, models, transaction
from django.db.models.fields import NOT_PROVIDED
from django.utils import timezone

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
from counties.common.copy_text import copy_rows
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

# The patterns come from Brazos's export of the same format, whose "Plumbing" values are bath
# counts. Brazoria's are mostly numbers whose meaning BCAD does not state: in the 2026 roll the
# patterns read 1 of 136,869 rows (docs/research/brazoria-2026-source-files.md). Order matters:
# fraction-style ("2 1/2") must be checked before plain slash ("2/1") since both use "/".
_BATHROOM_FRACTION_RE = re.compile(r"^(\d+)[\s,-]+1/2\s*(?:EA)?$", re.IGNORECASE)
_BATHROOM_DECIMAL_RE = re.compile(r"^(\d+)\.5$")
_BATHROOM_SLASH_RE = re.compile(r"^(\d+)[/\\](\d+)$")


def _parse_bathrooms(raw: str) -> tuple[Decimal | None, int | None]:
    """Parse a "Plumbing" attribute value into (full_baths, half_baths).
    Reads values such as "2/1", "2.5" and "2 1/2". Returns (None, None) for any other
    value, which is nearly every one in Brazoria's 2026 roll, rather than guessing."""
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
    # Most of Brazoria's values are numbers (e.g. "10", "8") whose meaning BCAD does not state,
    # so a plain number is left unread rather than shown as a bath count.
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


def _parsed_names(description: PacsFileDescription) -> tuple[str, ...]:
    """The fields that each parsed row of a file has."""
    return tuple(description.parse_fn(" " * description.minimum_length))


def _replace_year(
    model: type[models.Model],
    names: Iterable[str],
    records: Iterable[Mapping[str, Any]],
    *,
    tax_year: int,
    source_file: str,
) -> int:
    """Replace a tax year's rows with ``records``, in their order, and return their number.

    ``names`` are the columns that a record can give. A column that a record does not give gets
    its default, of the model or of the database.
    """
    given = {"tax_year": tax_year, "source_file": source_file}
    # COPY applies the defaults of the database only.
    defaults = {
        field.name: field.get_default()
        for field in model._meta.concrete_fields
        if not field.primary_key and field.db_default is NOT_PROVIDED
    }
    columns = tuple({**defaults, **dict.fromkeys(names), **given})

    def rows() -> Iterator[list[object]]:
        for record in records:
            values = {**defaults, **record, **given}
            yield [values[column] for column in columns]

    with transaction.atomic():
        model._default_manager.filter(tax_year=tax_year).delete()
        written = copy_rows(model._meta.db_table, columns, rows())
    logger.info("Loaded %s rows into %s (tax_year=%s)", written, model._meta.db_table, tax_year)
    return written


@contextmanager
def _temporary_table(
    name: str, columns: Mapping[str, str], rows: Iterable[Sequence[object]]
) -> Iterator[None]:
    """A temporary table with ``rows``, for one statement that joins it.

    It is dropped here and not at the commit, because one transaction can hold several loads.
    ``columns`` gives each column's type. Numbers are ``numeric``, which rounds nothing.
    """
    definition = ", ".join(f"{column} {kind}" for column, kind in columns.items())
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE TEMPORARY TABLE {name} ({definition})")
        copy_rows(name, tuple(columns), rows)
        cursor.execute(f"ANALYZE {name}")
        yield
        cursor.execute(f"DROP TABLE {name}")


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
        self.unknown_attribute_types: Counter[str] = Counter()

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

        Certified exports do repeat rows byte for byte (the 2026 roll has 2,584
        in APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT), so rejecting the source would
        block a real import. Dropping them here
        keeps persist from raising IntegrityError on unique-constrained tables
        and from doubling PropertyExtraFeature, which has no unique constraint.
        Inspection counts the same duplicates into ``duplicates_by_file`` and
        still rejects rows that share a key but differ.
        """
        seen: set[bytes] = set()
        duplicates = 0
        for source_record in iter_pacs_records(text_file):
            fields = parse_fn(source_record.text)
            # A digest keeps memory flat on the largest files.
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
        return _replace_year(
            self._PLAIN_LOAD_MODELS[description],
            _parsed_names(description),
            self._iter_year_matched_records(description, text_file, tax_year),
            tax_year=tax_year,
            source_file=text_file.name,
        )

    def _load_improvement_detail(self, text_file: Path, tax_year: int) -> int:
        """Load improvement details and roll certified building facts onto accounts.

        Living area is the sum of MAIN AREA detail rows, while year built and
        quality class come from the dominant main-area row. The parcel layer is
        not a source for these certified-year facts.

        All of them come from the parsed rows: the stored ones have no year built, and their
        amounts are rounded.
        """
        # The value of the most valuable row with a year, and that year. The first of equals stays.
        improvement_best: dict[tuple[str, str], tuple[Decimal, int]] = {}
        living_area_by_prop: dict[str, Decimal] = {}
        main_best: dict[str, tuple[Decimal, int | None, str]] = {}

        def details() -> Iterator[dict[str, Any]]:
            for fields in self._iter_year_matched_records(
                IMPROVEMENT_DETAIL_DESCRIPTION, text_file, tax_year
            ):
                year_built = fields.pop("year_built")
                prop_id = fields["prop_id"]
                detail_value = fields["detail_value"] or Decimal("0")
                key = (prop_id, fields["imp_id"])
                if year_built is not None and (
                    key not in improvement_best or detail_value > improvement_best[key][0]
                ):
                    improvement_best[key] = (detail_value, year_built)
                if fields["detail_description"].upper().startswith("MAIN AREA"):
                    quantity = fields["detail_quantity"]
                    if quantity is not None:
                        living_area_by_prop[prop_id] = (
                            living_area_by_prop.get(prop_id, Decimal(0)) + quantity
                        )
                    if prop_id not in main_best or detail_value > main_best[prop_id][0]:
                        main_best[prop_id] = (
                            detail_value,
                            year_built,
                            fields["detail_class_code"],
                        )
                yield fields

        with transaction.atomic():
            loaded = _replace_year(
                PropertyImprovementDetail,
                (n for n in _parsed_names(IMPROVEMENT_DETAIL_DESCRIPTION) if n != "year_built"),
                details(),
                tax_year=tax_year,
                source_file=text_file.name,
            )
            self._roll_up_improvement_years(improvement_best, tax_year)
            self._roll_up_building_facts(living_area_by_prop, main_best, tax_year)
        return loaded

    @staticmethod
    def _roll_up_improvement_years(
        best: Mapping[tuple[str, str], tuple[Decimal, int]], tax_year: int
    ) -> None:
        with (
            _temporary_table(
                "_improvement_year",
                {"prop_id": "text", "imp_id": "text", "year_built": "integer"},
                ((*key, year_built) for key, (_, year_built) in best.items()),
            ),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                UPDATE brazoria_cad_propertyimprovement AS improvement
                SET year_built = best.year_built
                FROM _improvement_year AS best
                WHERE improvement.prop_id = best.prop_id
                  AND improvement.imp_id = best.imp_id
                  AND improvement.tax_year = %s
                """,
                [tax_year],
            )
            logger.info("Rolled up year_built onto %d PropertyImprovement rows", cursor.rowcount)

    @staticmethod
    def _roll_up_building_facts(
        living_area: Mapping[str, Decimal],
        main_best: Mapping[str, tuple[Decimal, int | None, str]],
        tax_year: int,
    ) -> None:
        # Every home with a living area has a dominant main-area row too.
        with (
            _temporary_table(
                "_building_facts",
                {
                    "prop_id": "text",
                    "living_area": "numeric",
                    "year_built": "integer",
                    "class_code": "text",
                },
                (
                    (prop_id, living_area.get(prop_id), year_built, class_code)
                    for prop_id, (_, year_built, class_code) in main_best.items()
                ),
            ),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                UPDATE brazoria_cad_propertyaccount AS account
                SET living_area = facts.living_area,
                    year_built = facts.year_built,
                    class_code = facts.class_code
                FROM _building_facts AS facts
                WHERE account.prop_id = facts.prop_id AND account.tax_year = %s
                """,
                [tax_year],
            )
            logger.info("Rolled up building facts onto %d PropertyAccount rows", cursor.rowcount)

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
        assessed_value_by_prop: dict[str, Decimal] = {}
        rank_by_prop: dict[str, tuple[bool, int, Decimal]] = {}

        def exemptions() -> Iterator[tuple[object, ...]]:
            """The rows in ``columns``. Each has the assessed value of its own unit."""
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

                unit = (prop_id, fields["tax_unit_code"], fields["tax_unit_name"])
                yield *unit, "", "", None, assessed_value, assessed_value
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
                    unexplained = "Source net value does not reconcile with verified exemptions"
                    yield *unit, "UNVERIFIED", unexplained, None, None, None
                for amount_field, exemption_code in EXEMPTION_AMOUNT_FIELDS:
                    if amount := exemption_amounts.get(amount_field):
                        yield *unit, exemption_code, "", amount, taxable_value, assessed_value

        columns = {
            "account_number": "text",
            "tax_unit_code": "text",
            "tax_unit_name": "text",
            "exemption_code": "text",
            "exemption_description": "text",
            "exemption_amount": "numeric",
            "taxable_value": "numeric",
            "assessed_value": "numeric",
        }
        # The whole property's value is known only at the end of the file, and publication numbers
        # the rows in the order in which they are stored. So they wait in a table of their own.
        with (
            transaction.atomic(),
            _temporary_table(
                "_exemption",
                {"file_order": "bigint", **columns},
                ((number, *row) for number, row in enumerate(exemptions())),
            ),
            _temporary_table(
                "_whole_property",
                {"prop_id": "text PRIMARY KEY", "assessed_value": "numeric"},
                assessed_value_by_prop.items(),
            ),
            connection.cursor() as cursor,
        ):
            # county="brazoria" is load-bearing here: this table is shared with
            # Harris  -- an unscoped delete would also wipe
            # Harris's rows for the same tax_year.
            PropertyJurisdictionExemption.objects.filter(
                tax_year=tax_year, county="brazoria"
            ).delete()
            # Use the whole-property row's assessed value (post-agricultural deduction)
            # on every base row so partial units compare below the whole property.
            cursor.execute(
                """
                INSERT INTO data_propertyjurisdictionexemption (
                    account_number, tax_unit_code, tax_unit_name, exemption_code,
                    exemption_description, exemption_amount, taxable_value, assessed_value,
                    tax_year, county, source, created_at, updated_at
                )
                SELECT account_number, tax_unit_code, tax_unit_name, exemption_code,
                    exemption_description, exemption_amount, taxable_value,
                    CASE WHEN whole.assessed_value >= taxable_value
                            OR (taxable_value IS NULL AND whole.assessed_value IS NOT NULL)
                        THEN whole.assessed_value ELSE exemption.assessed_value END,
                    %(tax_year)s, 'brazoria', %(source)s, %(now)s, %(now)s
                FROM _exemption AS exemption
                LEFT JOIN _whole_property AS whole ON whole.prop_id = exemption.account_number
                ORDER BY file_order
                """,
                {
                    "tax_year": tax_year,
                    "source": text_file.name,
                    "now": timezone.now(),
                },
            )
            loaded = cursor.rowcount
            logger.info(
                "Loaded %s rows into %s (tax_year=%s, county=brazoria)",
                loaded,
                PropertyJurisdictionExemption._meta.db_table,
                tax_year,
            )
            # An account without a value in this file gets none: APPRAISAL_INFO.TXT gave it one
            # from before the agricultural deduction.
            cursor.execute(
                """
                UPDATE brazoria_cad_propertyaccount AS account
                SET assessed_value = (
                    SELECT whole.assessed_value FROM _whole_property AS whole
                    WHERE whole.prop_id = account.prop_id
                )
                WHERE account.tax_year = %s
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
        self.unparseable_bathrooms = 0
        self.unparseable_numeric_attributes = 0
        self.unknown_attribute_types = Counter()

        def features() -> Iterator[dict[str, Any]]:
            """The rows that are features. The others are collected or counted on the way."""
            for fields in self._iter_year_matched_records(
                IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, text_file, tax_year
            ):
                key = (fields["prop_id"], fields["imp_id"])
                attribute_type = fields.pop("attribute_type")
                attribute_value = fields.pop("attribute_value")

                if attribute_type == "Plumbing":
                    bathrooms, half_baths = _parse_bathrooms(attribute_value)
                    if bathrooms is None:
                        self.unparseable_bathrooms += 1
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
                            if value is None and attribute_value.strip():
                                self.unparseable_numeric_attributes += 1
                        if value is not None and value != "":
                            row[model_field] = value
                    continue

                if attribute_type not in FEATURE_ATTRIBUTE_TYPES:
                    if attribute_type not in IGNORED_ATTRIBUTE_TYPES:
                        self.unknown_attribute_types[attribute_type] += 1
                    continue

                yield {**fields, "feature_type": attribute_type, "feature_value": attribute_value}

        with transaction.atomic():
            extra_features = _replace_year(
                PropertyExtraFeature,
                (),
                features(),
                tax_year=tax_year,
                source_file=text_file.name,
            )
            characteristics = _replace_year(
                PropertyBuildingCharacteristic,
                (),
                (
                    {"prop_id": prop_id, "imp_id": imp_id, **row}
                    for (prop_id, imp_id), row in wide_fields.items()
                ),
                tax_year=tax_year,
                source_file=text_file.name,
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
        """Stage the certified source without changing database rows."""
        download_dir = working_source_root(Path(settings.BRAZORIA_DOWNLOAD_DIR))
        extract_root = working_source_root(Path(settings.BRAZORIA_EXTRACT_DIR), extracted=True)

        source_file = None
        url: str | None = None
        if options.skip_download:
            source_year = select_offline_source_year(options.tax_year, download_dir, extract_root)
            if source_year is None:
                raise CommandError(
                    "No retained certified archive or extracted files were found for "
                    "--skip-download. Drop --skip-download to fetch from BCAD, or place the "
                    "archive under the Brazoria downloads directory."
                )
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
        for warning in warnings:
            self.stdout.write(self.style.WARNING(warning))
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
