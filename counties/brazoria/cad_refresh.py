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
  4. Read each fixed-width .TXT file with the Rust reader (see
     counties/brazoria/parsers/pacs.py for the verified field layout) and write its rows
     with COPY, scoped to (and replacing) only that tax_year's existing rows.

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
from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, models, transaction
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
from counties.brazoria.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    PACS_FILE_DESCRIPTIONS,
    PacsFileDescription,
    account_fields,
    open_pacs_reader,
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
from counties.common.copy_text import (
    NUL_REFUSAL,
    replace_year,
    replace_year_with_text,
    temporary_table,
)
from counties.common.import_source_selection import warn_of_newer_version, working_source_root
from counties.common.models import ImportOperation
from counties.common.tax_models import PropertyJurisdictionExemption

if TYPE_CHECKING:
    from hcad_fast import PacsBatch, PacsProblem, PacsReader, PacsRules

logger = logging.getLogger("brazoria_cad")


class _Detail(NamedTuple):
    """The fields of a detail that make the facts of its improvement and of its home."""

    record: int
    prop_id: str
    imp_id: str
    detail_description: str
    detail_class_code: str
    year_built: int | None
    detail_quantity: Decimal | None
    detail_value: Decimal | None


class _Attribute(NamedTuple):
    record: int
    prop_id: str
    imp_id: str
    detail_seq: int
    attribute_type: str
    attribute_value: str


class _Entity(NamedTuple):
    """What one taxing entity has of one property."""

    record: int
    prop_id: str
    tax_unit_code: str
    tax_unit_name: str
    assessed_value: Decimal | None
    taxable_value: Decimal | None
    hs_amt: Decimal | None
    ov65_amt: Decimal | None
    dp_amt: Decimal | None


def _names(row_type: type[_Detail | _Attribute | _Entity]) -> tuple[str, ...]:
    """The fields to ask the reader for. It adds the record's number, which comes first."""
    return row_type._fields[1:]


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


def _attr_int_or_none(raw: str) -> int | None:
    """For "Number of Bedrooms"/"Number of Rooms" -- blank or non-numeric -> None."""
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _exemptions(row: _Entity) -> list[tuple[str, str, Decimal]]:
    """The field, the code and the amount of each exemption that ``row`` has."""
    amounts = {"hs_amt": row.hs_amt, "ov65_amt": row.ov65_amt, "dp_amt": row.dp_amt}
    return [
        (name, code, amount) for name, code in EXEMPTION_AMOUNT_FIELDS if (amount := amounts[name])
    ]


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


#: The files whose rows are stored as they are read, each with its model. The year built of a
#: detail is the exception: it has no column there.
_STORED_AS_READ: dict[PacsFileDescription, type[models.Model]] = {
    LAND_DETAIL_DESCRIPTION: PropertyLand,
    IMPROVEMENT_INFO_DESCRIPTION: PropertyImprovement,
    IMPROVEMENT_DETAIL_DESCRIPTION: PropertyImprovementDetail,
}


def _checked_batches(
    reader: PacsReader, description: PacsFileDescription, tax_year: int
) -> Iterator[PacsBatch]:
    """The batches of ``reader`` for the load. Inspection refused the other problems."""
    for batch in reader:
        for problem in batch.problems:
            if problem.kind == "unexpected":
                _require_matching_tax_year(description.filename, problem.value, tax_year)
            elif problem.kind == "nul":
                raise ValueError(NUL_REFUSAL)
        yield batch


def _warn_of_copies(text_file: Path, copies: int) -> None:
    """Certified exports do repeat rows byte for byte (the 2026 roll has 2,584 in
    APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT), so rejecting the source would block a real
    import. Dropping them keeps persist from raising IntegrityError on unique-constrained
    tables and from doubling PropertyExtraFeature, which has no unique constraint. Inspection
    counts the same duplicates into ``duplicates_by_file`` and still rejects rows that share a
    key but differ.
    """
    if copies:
        logger.warning("%s: dropped %d exact duplicate source rows", text_file.name, copies)


_INFO_NAMES = tuple(spec.name for spec in INFO_DESCRIPTION.layout)


def _account(values: tuple[Any, ...]) -> tuple[int, dict[str, Any]]:
    """The record's number and the account of a row that has all fields of the layout."""
    record, *read = values
    return record, account_fields(dict(zip(_INFO_NAMES, read, strict=True)))


class CadRefreshStage:
    """Prepare, persist, and clean up the certified CAD source for one year."""

    name = "cad"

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

    def _load_file(self, description: PacsFileDescription, text_file: Path, tax_year: int) -> int:
        # Scoped to this tax_year (not a blind TRUNCATE) so re-running for one
        # year doesn't destroy other years' already-loaded data.
        if description is INFO_DESCRIPTION:
            return self._load_accounts(text_file, tax_year)
        return self._load_as_read(description, text_file, tax_year)

    def _load_accounts(self, text_file: Path, tax_year: int) -> int:
        blank = {spec.name: "" if spec.kind == "text" else None for spec in INFO_DESCRIPTION.layout}

        def accounts() -> Iterator[dict[str, Any]]:
            reader = open_pacs_reader(
                text_file,
                INFO_DESCRIPTION.layout,
                expected={"tax_year": tax_year},
                rows=_INFO_NAMES,
            )
            # The reader drops the rows that are equal as read. These are equal as stored.
            seen: set[bytes] = set()
            copies = 0
            for batch in _checked_batches(reader, INFO_DESCRIPTION, tax_year):
                for _, fields in map(_account, batch.rows):
                    fingerprint = row_fingerprint(fields)
                    if fingerprint in seen:
                        copies += 1
                        continue
                    seen.add(fingerprint)
                    yield fields
            _warn_of_copies(text_file, reader.duplicates + copies)

        return replace_year(
            PropertyAccount,
            account_fields(blank),
            accounts(),
            tax_year=tax_year,
            source_file=text_file.name,
            log=logger,
        )

    def _load_as_read(
        self,
        description: PacsFileDescription,
        text_file: Path,
        tax_year: int,
        *,
        not_stored: str | None = None,
        rows: Sequence[str] = (),
        collect: Callable[[PacsBatch], None] = lambda batch: None,
    ) -> int:
        """Load a file whose rows are stored as they are read, straight from the Rust reader.

        ``collect`` gets each batch on the way, with the fields ``rows`` of its rows.
        """
        names = [
            spec.name for spec in description.layout if spec.name not in ("tax_year", not_stored)
        ]

        def blocks(common: Sequence[str | None]) -> Iterator[bytes]:
            reader = open_pacs_reader(
                text_file,
                description.layout,
                expected={"tax_year": tax_year},
                rows=rows,
                copy=names,
                constants=common,
            )
            for batch in _checked_batches(reader, description, tax_year):
                collect(batch)
                yield batch.copy_text
            _warn_of_copies(text_file, reader.duplicates)

        return replace_year_with_text(
            _STORED_AS_READ[description],
            names,
            blocks,
            tax_year=tax_year,
            source_file=text_file.name,
            log=logger,
        )

    def _load_improvement_detail(self, text_file: Path, tax_year: int) -> int:
        """Load improvement details and roll certified building facts onto accounts.

        Living area is the sum of MAIN AREA detail rows, while year built and
        quality class come from the dominant main-area row. The parcel layer is
        not a source for these certified-year facts.

        All of them come from the rows as read: the stored ones have no year built, and their
        amounts are rounded.
        """
        # The value of the most valuable row with a year, and that year. The first of equals stays.
        improvement_best: dict[tuple[str, str], tuple[Decimal, int]] = {}
        living_area_by_prop: dict[str, Decimal] = {}
        main_best: dict[str, tuple[Decimal, int | None, str]] = {}

        def collect(batch: PacsBatch) -> None:
            for row in map(_Detail._make, batch.rows):
                detail_value = row.detail_value or Decimal("0")
                key = (row.prop_id, row.imp_id)
                if row.year_built is not None and (
                    key not in improvement_best or detail_value > improvement_best[key][0]
                ):
                    improvement_best[key] = (detail_value, row.year_built)
                if not row.detail_description.upper().startswith("MAIN AREA"):
                    continue
                if row.detail_quantity is not None:
                    living_area_by_prop[row.prop_id] = (
                        living_area_by_prop.get(row.prop_id, Decimal(0)) + row.detail_quantity
                    )
                if row.prop_id not in main_best or detail_value > main_best[row.prop_id][0]:
                    main_best[row.prop_id] = (detail_value, row.year_built, row.detail_class_code)

        with transaction.atomic():
            loaded = self._load_as_read(
                IMPROVEMENT_DETAIL_DESCRIPTION,
                text_file,
                tax_year,
                not_stored="year_built",
                rows=_names(_Detail),
                collect=collect,
            )
            self._roll_up_improvement_years(improvement_best, tax_year)
            self._roll_up_building_facts(living_area_by_prop, main_best, tax_year)
        return loaded

    @staticmethod
    def _roll_up_improvement_years(
        best: Mapping[tuple[str, str], tuple[Decimal, int]], tax_year: int
    ) -> None:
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
            temporary_table(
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
            reader = open_pacs_reader(
                text_file,
                ENTITY_INFO_DESCRIPTION.layout,
                expected={"tax_year": tax_year},
                rows=_names(_Entity),
            )
            for batch in _checked_batches(reader, ENTITY_INFO_DESCRIPTION, tax_year):
                for row in map(_Entity._make, batch.rows):
                    yield from rows_of(row)
            _warn_of_copies(text_file, reader.duplicates)

        def rows_of(row: _Entity) -> Iterator[tuple[object, ...]]:
            prop_id, assessed_value = row.prop_id, row.assessed_value
            if assessed_value is not None:
                rank = whole_property_rank(row.tax_unit_code, assessed_value)
                if prop_id not in rank_by_prop or rank > rank_by_prop[prop_id]:
                    rank_by_prop[prop_id] = rank
                    assessed_value_by_prop[prop_id] = assessed_value

            unit = (prop_id, row.tax_unit_code, row.tax_unit_name)
            yield *unit, "", "", None, assessed_value, assessed_value
            amounts = _exemptions(row)
            verified_total = sum(amount for _, _, amount in amounts)
            if (
                assessed_value is None
                or row.taxable_value is None
                or max(Decimal(0), assessed_value - verified_total) != row.taxable_value
            ):
                unexplained = "Source net value does not reconcile with verified exemptions"
                yield *unit, "UNVERIFIED", unexplained, None, None, None
            for _, code, amount in amounts:
                yield *unit, code, "", amount, row.taxable_value, assessed_value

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
            temporary_table(
                "_exemption",
                {"file_order": "bigint", **columns},
                ((number, *row) for number, row in enumerate(exemptions())),
            ),
            temporary_table(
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
            reader = open_pacs_reader(
                text_file,
                IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.layout,
                expected={"tax_year": tax_year},
                rows=_names(_Attribute),
            )
            for batch in _checked_batches(reader, IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, tax_year):
                for row in map(_Attribute._make, batch.rows):
                    column = WIDE_ATTRIBUTE_FIELDS.get(row.attribute_type)
                    if row.attribute_type == "Plumbing":
                        bathrooms, half_baths = _parse_bathrooms(row.attribute_value)
                        if bathrooms is None:
                            self.unparseable_bathrooms += 1
                            continue
                        kept = wide_fields.setdefault((row.prop_id, row.imp_id), {})
                        kept.setdefault("bathrooms", bathrooms)
                        kept.setdefault("half_baths", half_baths)
                    elif column is not None:
                        kept = wide_fields.setdefault((row.prop_id, row.imp_id), {})
                        if column in kept:
                            continue
                        value: str | int | None = row.attribute_value
                        if column in ("bedrooms", "room_count"):
                            value = _attr_int_or_none(row.attribute_value)
                            if value is None and row.attribute_value:
                                self.unparseable_numeric_attributes += 1
                        if value is not None and value != "":
                            kept[column] = value
                    elif row.attribute_type in FEATURE_ATTRIBUTE_TYPES:
                        yield {
                            "prop_id": row.prop_id,
                            "imp_id": row.imp_id,
                            "detail_seq": row.detail_seq,
                            "feature_type": row.attribute_type,
                            "feature_value": row.attribute_value,
                        }
                    elif row.attribute_type not in IGNORED_ATTRIBUTE_TYPES:
                        self.unknown_attribute_types[row.attribute_type] += 1
            _warn_of_copies(text_file, reader.duplicates)

        with transaction.atomic():
            extra_features = replace_year(
                PropertyExtraFeature,
                (),
                features(),
                tax_year=tax_year,
                source_file=text_file.name,
                log=logger,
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
            if description in special_loaders:
                results[description.filename] = special_loaders[description](text_file, tax_year)
            else:
                results[description.filename] = self._load_file(description, text_file, tax_year)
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


#: Why the import refuses a row by a rule of this county, if it does. It gets the rows of one
#: file in their order.
_RowCheck = Callable[[tuple[Any, ...]], str | None]


def _malformed(description: PacsFileDescription, field: str | None, record: int) -> str:
    return f"Malformed numeric {field} in {description.filename}, row {record}."


def _conflicting(description: PacsFileDescription, record: int) -> str:
    return f"Conflicting canonical key in {description.filename}, row {record}."


class _AccountCheck:
    """Compares the accounts as they are stored, and counts the copies among those it gets."""

    def __init__(self) -> None:
        self.copies = 0
        self._limits = limits_by_column(PropertyAccount)
        self._seen: dict[str, bytes] = {}

    def __call__(self, values: tuple[Any, ...]) -> str | None:
        record, fields = _account(values)
        for name, number in fields.items():
            if name in self._limits and not fits_column(number, self._limits[name]):
                return _malformed(INFO_DESCRIPTION, name, record)
        prop_id, fingerprint = fields["prop_id"], row_fingerprint(fields)
        if prop_id not in self._seen:
            self._seen[prop_id] = fingerprint
        elif self._seen[prop_id] != fingerprint:
            return _conflicting(INFO_DESCRIPTION, record)
        else:
            self.copies += 1
        return None


def _entity_check() -> _RowCheck:
    """Follows ``_load_entity_info``: only a row with an exemption stores its taxable value."""
    limits = limits_by_column(PropertyJurisdictionExemption)

    def check(values: tuple[Any, ...]) -> str | None:
        row = _Entity._make(values)
        # PropertyAccount.assessed_value, which gets this number too, has the same size.
        stored = [("assessed_value", row.assessed_value, limits["assessed_value"])]
        if exemptions := _exemptions(row):
            stored += [(name, amount, limits["exemption_amount"]) for name, _, amount in exemptions]
            stored.append(("taxable_value", row.taxable_value, limits["taxable_value"]))
        for name, number, column_limits in stored:
            if not fits_column(number, column_limits):
                return _malformed(ENTITY_INFO_DESCRIPTION, name, row.record)
        return None

    return check


def _attribute_check() -> _RowCheck:
    """Follows ``_load_improvement_detail_attr``: an improvement keeps its first readable value
    of each column, and only an extra feature stores its ``detail_seq``."""
    limits = limits_by_column(PropertyBuildingCharacteristic)
    feature_limits = limits_by_column(PropertyExtraFeature)
    kept: set[tuple[str, str, str]] = set()

    def too_large(row: _Attribute) -> str | None:
        if row.attribute_type == "Plumbing":
            column = "bathrooms"
        elif row.attribute_type in WIDE_ATTRIBUTE_FIELDS:
            column = WIDE_ATTRIBUTE_FIELDS[row.attribute_type]
            if column not in limits:
                return None
        elif row.attribute_type in FEATURE_ATTRIBUTE_TYPES:
            fits = fits_column(row.detail_seq, feature_limits["detail_seq"])
            return None if fits else "detail_seq"
        else:
            return None

        key = (row.prop_id, row.imp_id, column)
        if key in kept:
            return None
        number: Decimal | int | None
        if column == "bathrooms":
            # The half baths always fit: the ten characters of the value leave them eight digits.
            number, _ = _parse_bathrooms(row.attribute_value)
        else:
            number = _attr_int_or_none(row.attribute_value)
        if number is None:
            return None
        kept.add(key)
        return None if fits_column(number, limits[column]) else "attribute_value"

    def check(values: tuple[Any, ...]) -> str | None:
        row = _Attribute._make(values)
        name = too_large(row)
        return name and _malformed(IMPROVEMENT_DETAIL_ATTR_DESCRIPTION, name, row.record)

    return check


def _inspect_file(
    description: PacsFileDescription, text_file: Path, tax_year: int
) -> tuple[int, int]:
    """Check one file. Returns the number of its records and of the copies among them."""
    rules: PacsRules = {
        "required": description.required_fields,
        "expected": {"tax_year": tax_year},
        "digits": {"prop_id": 12},
    }
    check: _RowCheck | None = None
    accounts = None
    if description is INFO_DESCRIPTION:
        # Without the key: the reader would compare the rows before this county's rules.
        rules["rows"] = _INFO_NAMES
        check = accounts = _AccountCheck()
    else:
        rules["key"] = description.identity_key
        if description is ENTITY_INFO_DESCRIPTION:
            rules["rows"] = _names(_Entity)
            check = _entity_check()
        elif description is IMPROVEMENT_DETAIL_ATTR_DESCRIPTION:
            rules["rows"] = _names(_Attribute)
            check = _attribute_check()
        else:
            limits = limits_by_column(_STORED_AS_READ[description])
            names = [spec.name for spec in description.layout]
            rules["limits"] = {name: limits[name] for name in names if name in limits}

    reader = open_pacs_reader(text_file, description.layout, **rules)
    for batch in reader:
        problem = batch.problems[0] if batch.problems else None
        if check is not None:
            for row in batch.rows:
                # A row's own check is after those of the reader, but for the one of its key.
                if problem is not None and (
                    row[0] > problem.record
                    or (row[0] == problem.record and problem.kind != "conflict")
                ):
                    break
                if refusal := check(row):
                    raise CommandError(refusal)
        if problem is not None:
            raise CommandError(_refusal(description, problem, reader.record_length))
    if not reader.records:
        raise CommandError(
            f"CAD preflight failed PACS key/year integrity for {description.filename}."
        )
    return reader.records, reader.duplicates + (accounts.copies if accounts else 0)


def _refusal(description: PacsFileDescription, problem: PacsProblem, record_length: int) -> str:
    """Why the first problem of a file refuses it."""
    filename = description.filename
    match problem.kind:
        case "length":
            return (
                f"CAD preflight failed PACS record length for {filename}, line {problem.line}: "
                f"{problem.value:,} characters, but the file's records have {record_length:,}."
            )
        case "short" if description is INFO_DESCRIPTION and predates_circuit_breaker(record_length):
            return (
                "This certified export predates the circuit-breaker cap field: the records "
                f"in {filename} have {record_length:,} characters and end before it. "
                "Property data can be loaded only from the 2024 export or a later one."
            )
        case "short" | "unexpected" | "blank":
            return f"CAD preflight failed PACS key/year integrity for {filename}."
        case "digits":
            return f"Invalid canonical property key in {filename}, row {problem.record}."
        case "conflict":
            return _conflicting(description, problem.record)
    return _malformed(description, problem.field, problem.record)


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
        counts[filename], duplicates[filename] = _inspect_file(
            description, payload.text_files[filename], preparation.target_year
        )
    operation.evidence["cad_inspection"] = {
        "records_by_file": counts,
        "duplicates_by_file": duplicates,
    }
    return StageResult(name="cad", metrics=counts)
