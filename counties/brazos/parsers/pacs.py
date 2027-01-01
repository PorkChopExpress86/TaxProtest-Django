"""BCAD PACS-format fixed-width parsers.

The BCAD certified export (``APPRAISAL_*.TXT``) is fixed-width, CRLF-terminated,
with no delimiter and no header row. Offsets below were verified against a real
2025 certified export (see ``counties/brazos/var/extracted/<year>/`` after running
``load_brazos_cad``) by scanning entire files for uniform line length, per-column
value-frequency, and cross-file value matches — not guessed from the file
headers a normal CSV would have. See ``counties/brazos/tests/test_parsers.py`` for
fixtures that pin these offsets down as regression tests.

Money fields in the files read here are either whole dollars (``_money_flat``) or
contain a literal decimal point (``_decimal_literal``, as do ``detail_value`` and
``detail_quantity`` in APPRAISAL_IMPROVEMENT_DETAIL.TXT); no money field has
implied decimals. Acreage has 4 implied decimal places (``_qty4``).

``APPRAISAL_INFO.TXT`` holds the *owner's mailing* address as well as the
property's own; do not use one for the other. The ``mailing_*`` fields below are
the owner's (wayfinder ticket #4): that address is duplicated elsewhere in the
same 9,247-char record alongside owner-identifying fields, at least one sampled
row has an internally inconsistent city/state/zip combination consistent with two
different real-world addresses being read through the same byte range, and it
matches the GIS parcel shapefile's own separate mailing-address fields exactly for
a cross-checked test property. ``situs_address``, ``situs_city`` and ``situs_zip`` are
the property's (#328, #337). The GIS stage takes ``situs_address`` from that shapefile
only where this file has none.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TextIO, TypedDict, Unpack, cast

import hcad_fast

if TYPE_CHECKING:
    from hcad_fast import PacsKind, PacsRules

#: Every reader of a PACS ``APPRAISAL_*.TXT`` file decodes with this. Offsets
#: in the layouts below are byte positions: each file in the real 2026 export
#: has one uniform byte width per line and no byte above 0x7F, so the true
#: charset is unconfirmed. A single-byte decoding maps each byte to exactly one
#: character, so later fields keep their offsets whatever a future export
#: carries; at worst a non-ASCII text field reads as the wrong letters.
PACS_ENCODING = "latin-1"


#: How many of a file's first lines show its record length. In every real export (2016 to
#: 2026) all records of a file have one length.
_RECORD_LENGTH_SAMPLE = 1000


class PacsRecord(NamedTuple):
    """One record of a PACS file, without the line terminator that ends it."""

    #: The line the record starts on, counted from 1.
    line_number: int
    #: Holds any line breaks inside the record, so every field keeps its position.
    text: str
    #: The length the file's records have. This one's own differs if it is not whole.
    record_length: int

    @property
    def is_whole(self) -> bool:
        return len(self.text) == self.record_length


def _open_pacs(path: Path) -> TextIO:
    # newline="" keeps the terminators, which count toward a split record's length.
    return path.open("r", encoding=PACS_ENCODING, newline="")


def _file_record_length(path: Path) -> int:
    """The commonest length of a file's first lines, the longest of those that tie."""
    with _open_pacs(path) as fh:
        lengths = Counter(
            len(line.rstrip("\r\n")) for line in islice(fh, _RECORD_LENGTH_SAMPLE) if line.strip()
        )
    return max(lengths, key=lambda length: (lengths[length], length), default=0)


def iter_pacs_records(path: Path) -> Iterator[PacsRecord]:
    """Yield each record of a PACS file, skipping blank lines between records.

    A line break typed into a field splits its record over several lines, as in one
    APPRAISAL_INFO.TXT record of the 2024 export. The pieces are joined only when they
    add up exactly to the file's record length, their line breaks included. Any other
    line of another length is yielded alone, and ``is_whole`` is then false.
    """
    record_length = _file_record_length(path)
    with _open_pacs(path) as fh:
        numbered = enumerate(fh, 1)
        # Lines read to complete a record that did not add up, to be read again.
        unread: deque[tuple[int, str]] = deque()
        while (first := _next_line(unread, numbered)) is not None:
            line_number, joined = first
            if not joined.strip():
                continue
            text = joined.rstrip("\r\n")
            following: list[tuple[int, str]] = []
            while len(text) < record_length:
                if (piece := _next_line(unread, numbered)) is None:
                    break
                following.append(piece)
                text = joined + piece[1].rstrip("\r\n")
                joined += piece[1]
            if following and len(text) != record_length:
                unread.extendleft(reversed(following))
                text = first[1].rstrip("\r\n")
            yield PacsRecord(line_number, text, record_length)


def _next_line(
    unread: deque[tuple[int, str]], numbered: Iterator[tuple[int, str]]
) -> tuple[int, str] | None:
    return unread.popleft() if unread else next(numbered, None)


@dataclass(frozen=True)
class FieldSpec:
    """One fixed-width field: ``line[start:end]`` cast via ``cast``."""

    name: str
    start: int
    end: int
    cast: Callable[[str], Any]


_WHITESPACE_RE = re.compile(r"\s+")


def _text(raw: str) -> str:
    """Strip and collapse internal whitespace runs to a single space.

    Confirmed real: APPRAISAL_INFO.TXT's owner_name field can contain a
    literal double space mid-string (e.g. "MILLER NORMAN B  & LESLIE B",
    verified against raw bytes) -- an artifact of how BCAD concatenates
    name components, not something worth preserving. BCAD's own live
    property search collapses it for display; matching that avoids a
    false-positive mismatch when cross-checking ingested data against it
    (see validate_brazos_against_source)."""
    return _WHITESPACE_RE.sub(" ", raw.strip())


#: Gives Infinity or NaN where Decimal's own arithmetic raises, so that a parser never fails
#: and CAD inspection can say which field is wrong.
_UNTRAPPED = Context(traps=[])


def _qty4(raw: str) -> Decimal | None:
    """4 implied decimal places (acreage only), e.g. ``'00000005739000'``
    -> ``Decimal('573.9000')``."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        return _UNTRAPPED.divide(Decimal(raw), 10000)
    except InvalidOperation:
        return None


def _decimal_literal(raw: str) -> Decimal | None:
    """Field already contains a literal decimal point, e.g. ``'00001800.000000'``."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _money_flat(raw: str) -> Decimal | None:
    """Whole dollars, e.g. ``'000000000075000'`` -> ``Decimal('75000')``.

    Used for land value and for every amount in APPRAISAL_INFO.TXT and
    APPRAISAL_ENTITY_INFO.TXT. Confirmed for land value against BCAD's
    property-level land components, for the property-level values by adding them
    up (docs/research/brazos-values.md), and for the entity amounts by reconciling
    non-round-number rows against assessed_val - taxable_val
    (docs/research/brazos-exemptions.md)."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _int_or_none(raw: str) -> int | None:
    """Blank or all-zero (e.g. year_built '0000' meaning N/A) -> None."""
    raw = raw.strip()
    if not raw or raw.strip("0") == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _int_or_zero(raw: str) -> int:
    """For NOT NULL integer fields (land_seq, detail_seq) — never returns None."""
    raw = raw.strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


#: What ``hcad_fast.PacsReader`` calls each cast. It gives the same values.
_READER_KINDS: dict[Callable[[str], Any], PacsKind] = {
    _text: "text",
    _int_or_none: "whole",
    _int_or_zero: "whole_or_zero",
    _decimal_literal: "decimal",
    _money_flat: "decimal",
    _qty4: "decimal",
}


def open_pacs_reader(
    path: Path, layout: Sequence[FieldSpec], **rules: Unpack[PacsRules]
) -> hcad_fast.PacsReader:
    """The Rust reader on the fields of ``layout``, with ``rules`` of its own interface."""
    return hcad_fast.PacsReader(
        path,
        [(spec.name, spec.start, spec.end, _READER_KINDS[spec.cast]) for spec in layout],
        implied_places={spec.name: 4 for spec in layout if spec.cast is _qty4},
        **rules,
    )


def parse_fixed_width(line: str, layout: Sequence[FieldSpec]) -> dict[str, Any]:
    return {spec.name: spec.cast(line[spec.start : spec.end]) for spec in layout}


def row_fingerprint(fields: Mapping[str, Any]) -> bytes:
    """A compact digest of one parsed row; equal rows share it.

    Inspection counts exact duplicate rows with it and persist drops them with
    it, so the two always agree on what an exact duplicate is.
    """
    return hashlib.sha256(repr(fields).encode()).digest()


def malformed_numeric_fields(line: str, layout: Sequence[FieldSpec]) -> list[str]:
    """Names of numeric fields whose non-blank text is not a finite number.

    Integer fields must also hold a whole number. The casts above read such
    text as None or 0 without saying so, so a caller that must not trust a
    silent None asks here first.
    """
    malformed = []
    for spec in layout:
        raw = line[spec.start : spec.end].strip()
        if not raw or spec.cast is _text:
            continue
        try:
            numeric = Decimal(raw)
        except InvalidOperation:
            malformed.append(spec.name)
            continue
        if not numeric.is_finite() or (
            spec.cast in (_int_or_none, _int_or_zero) and numeric != numeric.to_integral_value()
        ):
            malformed.append(spec.name)
    return malformed


def whole_number_fields(layout: Sequence[FieldSpec]) -> tuple[FieldSpec, ...]:
    """The fields of ``layout`` that hold a whole number."""
    return tuple(spec for spec in layout if spec.cast in (_int_or_none, _int_or_zero))


def malformed_whole_numbers(line: str, fields: Sequence[FieldSpec]) -> list[str]:
    """Names of those ``whole_number_fields`` that hold anything but the digits 0 to 9.

    A blank field is not malformed. ``malformed_numeric_fields`` also accepts a sign, ``7.0``
    and ``2E3``. The casts store a sign as part of the number, and read the other two as None
    or 0 without saying so.
    """
    malformed = []
    for spec in fields:
        raw = line[spec.start : spec.end].strip()
        # Not isdigit: it also accepts the superscripts of latin-1, which int() cannot read.
        if raw and not raw.isdecimal():
            malformed.append(spec.name)
    return malformed


# ---------------------------------------------------------------- APPRAISAL_LAND_DETAIL.TXT
# 199 chars/line. -> brazos_cad.models.PropertyLand
# The acreage and land value offsets follow BCAD's official file layout (version
# 8.0.34) and were checked against every row of the 2025 and 2026 exports; see
# docs/research/brazos-values.md. The agricultural value (170:184) is a separate
# whole-dollar field and is not loaded. land_value stays last because it ends
# furthest: PacsFileDescription.minimum_length reads the last field's end.
LAND_DETAIL_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("tax_year", 12, 16, _int_or_none),
    FieldSpec("land_seq", 16, 28, _int_or_zero),
    FieldSpec("land_use_code", 28, 32, _text),
    FieldSpec("land_use_description", 38, 63, _text),
    FieldSpec("acreage", 69, 83, _qty4),
    FieldSpec("land_value", 140, 154, _money_flat),
)


def parse_land_detail_line(line: str) -> dict[str, Any]:
    return parse_fixed_width(line, LAND_DETAIL_LAYOUT)


# ------------------------------------------------------------ APPRAISAL_IMPROVEMENT_INFO.TXT
# 114 chars/line. -> brazos_cad.models.PropertyImprovement
# improvement_value and square_feet are NOT populated from this file. Positions
# below are 1-based and inclusive, as in BCAD's layout. The improvement value is
# at 70-83, with a literal decimal point, and is above zero on nearly every row;
# loading it is separate work. 84-98 is the homesite percentage, not square feet.
# The field that is zero on every row is the omitted-improvement value (100-114).
IMPROVEMENT_INFO_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("tax_year", 12, 16, _int_or_none),
    FieldSpec("imp_id", 16, 28, _text),
    FieldSpec("improvement_type", 28, 31, _text),
    FieldSpec("improvement_description", 38, 49, _text),
)


def parse_improvement_info_line(line: str) -> dict[str, Any]:
    return parse_fixed_width(line, IMPROVEMENT_INFO_LAYOUT)


# ---------------------------------------------------------- APPRAISAL_IMPROVEMENT_DETAIL.TXT
# 622 chars/line. -> brazos_cad.models.PropertyImprovementDetail
# detail_unit (122:622) is a free-text tail, NOT a short unit code — real
# content runs up to ~500 chars (construction/perimeter codes like
# "R30,U60,L30,D60"), hence the model field is a TextField, not CharField(32).
IMPROVEMENT_DETAIL_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("tax_year", 12, 16, _int_or_none),
    FieldSpec("imp_id", 16, 28, _text),
    FieldSpec("detail_seq", 28, 40, _int_or_zero),
    FieldSpec("detail_description", 50, 75, _text),
    FieldSpec("year_built", 85, 89, _int_or_none),
    FieldSpec("detail_quantity", 93, 108, _decimal_literal),
    FieldSpec("detail_value", 108, 122, _decimal_literal),
    FieldSpec("detail_unit", 122, 622, _text),
)


def parse_improvement_detail_line(line: str) -> dict[str, Any]:
    return parse_fixed_width(line, IMPROVEMENT_DETAIL_LAYOUT)


# ------------------------------------------------------------ APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT
# 87 chars/line. One row per (improvement detail, attribute) -- bedroom/
# bathroom/room counts and construction-material codes, plus feature rows
# (fireplace, patio, carport, pool, etc.), encoded as attribute-type/value
# pairs rather than columns. See load_brazos_cad.py for how these get
# classified/routed into PropertyBuildingCharacteristic (wide, one row per
# improvement) vs PropertyExtraFeature (long, one row per feature).
# `detail_seq` (28:40) verified to match PropertyImprovementDetail.detail_seq
# for the same imp_id -- confirms each attribute row is tied to a specific
# detail row, not just the improvement as a whole. The second unlabeled
# field (40:52) was checked and is NOT a reliable unique row id (325,289
# distinct values across 394,291 rows) -- not decoded further, not needed.
# `attribute_value` (77:87) is only 10 chars -- confirmed BCAD genuinely
# truncates free-text "Other Feature" values there (real sampled values:
# "STORAGE BU", "COVERED PA", "WOOD DECK "), not a parsing artifact.
IMPROVEMENT_DETAIL_ATTR_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("tax_year", 12, 16, _int_or_none),
    FieldSpec("imp_id", 16, 28, _text),
    FieldSpec("detail_seq", 28, 40, _int_or_zero),
    FieldSpec("attribute_type", 52, 77, _text),
    FieldSpec("attribute_value", 77, 87, _text),
)


def parse_improvement_detail_attr_line(line: str) -> dict[str, Any]:
    return parse_fixed_width(line, IMPROVEMENT_DETAIL_ATTR_LAYOUT)


# ------------------------------------------------------------------- APPRAISAL_ENTITY_INFO.TXT
# 2750 chars/line. One row per (property, taxing entity, year) -- the real
# analog of counties.common.tax_models.PropertyJurisdictionExemption (wide: one column per
# exemption type, needs unpivoting into that model's long per-code-row shape).
# Offsets verified against real 2025 export bytes; see
# docs/research/brazos-exemptions.md for the full methodology (wayfinder tickets
# #10, #11).
#
# Only hs_amt/ov65_amt/dp_amt are parsed here -- the only three amount fields
# independently confirmed correct via cross-checks against freeze_exempt_type_cd
# and assessed_val-taxable_val reconciliation. dv_amt is deliberately NOT
# parsed: research found it does not reliably represent the total
# disabled-veteran exemption (one sampled property with a DV exemption showed
# dv_amt=0 despite taxable_val=$0), so including it risks silently
# understating a real exemption rather than just omitting an unconfirmed one.
# The ab/en/fr/ht/pro/pc/so/ex366/ch exemption types (APPRAISAL_INFO.TXT,
# byte 2723-2731) are unverified entirely and not sourced from any file.
#
# market_value/appraised_value/assessed_value cover only the part of the property
# that lies in the row's entity. Most properties lie wholly in each of their
# entities, so their rows agree; the rest need the row that covers the whole
# property (tax_units.whole_property_rank, #311). The 2022 export's record length
# differs (2,614 vs 2025's 2,750 bytes -- the format has grown over time), but it
# has these same fields at these same offsets. APPRAISAL_INFO.TXT
# also has property-wide appraised and assessed values, in whole dollars, and
# they do reconcile with this file. The assessed value at 1946-1960 (1-based,
# inclusive) is before the agricultural deduction; the one at 8618-8632 is after
# it and matches the whole-property row here on all but about 20 real properties a
# year. Neither is loaded (see docs/research/brazos-values.md).
#
# appraised_value > assessed_value indicates a value-capping reduction
# applied that year (unlike the entity-specific hs_amt/ov65_amt/dp_amt exemptions
# that separately reduce taxable_value) -- used as this county's cap_account
# signal for AssessmentHistory.
ENTITY_INFO_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("tax_year", 12, 17, _int_or_none),
    FieldSpec("entity_id", 41, 53, _text),
    FieldSpec("tax_unit_code", 53, 63, _text),
    FieldSpec("tax_unit_name", 63, 113, _text),
    FieldSpec("assessed_value", 148, 163, _money_flat),
    FieldSpec("taxable_value", 163, 178, _money_flat),
    FieldSpec("hs_amt", 298, 313, _money_flat),
    FieldSpec("ov65_amt", 313, 328, _money_flat),
    FieldSpec("dp_amt", 328, 343, _money_flat),
    FieldSpec("market_value", 388, 403, _money_flat),
    FieldSpec("appraised_value", 403, 418, _money_flat),
)


class EntityInfoRow(TypedDict):
    """One parsed line from APPRAISAL_ENTITY_INFO.TXT; field set/types mirror
    ENTITY_INFO_LAYOUT exactly. Two independent callers (``load_brazos_cad``'s
    ``_load_entity_info`` and ``history_year.examine``) pull fields out of this
    shape -- typing it means a field renamed here, or a typo at either call site,
    is a mypy error instead of a silent ``KeyError``/``None`` deep inside a
    bulk-load loop.
    """

    prop_id: str
    tax_year: int | None
    entity_id: str
    tax_unit_code: str
    tax_unit_name: str
    assessed_value: Decimal | None
    taxable_value: Decimal | None
    hs_amt: Decimal | None
    ov65_amt: Decimal | None
    dp_amt: Decimal | None
    market_value: Decimal | None
    appraised_value: Decimal | None


def parse_entity_info_line(line: str) -> EntityInfoRow:
    return cast(EntityInfoRow, parse_fixed_width(line, ENTITY_INFO_LAYOUT))


# --------------------------------------------------------------------------- APPRAISAL_INFO.TXT
# 9,247 chars/line in the 2025 export, 9,714 in 2026 (large composite record; only
# the fields below are decoded). -> brazos_cad.models.PropertyAccount: property_type, owner_name,
# mailing_*, situs_address, situs_city, situs_zip, the certified values and the two cap
# amounts.
#
# Certified values: whole dollars, one figure per property, at the positions in
# BCAD's official layout (version 8.0.34), checked against every row of the 2025 and
# 2026 exports (docs/research/brazos-values.md).
#   - total_value is market value, before the agricultural deduction.
#   - land_value and improvement_value each add a homestead and a non-homestead
#     component. land_value leaves out land valued for agriculture or timber, which
#     has fields of its own (not loaded), so on those properties land plus
#     improvements is less than total_value.
#   - the appraised and assessed values here are before the agricultural deduction and
#     are not loaded. assessed_value comes from APPRAISAL_ENTITY_INFO.TXT.
# Do not take any of them from the GIS parcel shapefile, whose dollar values are not
# certified-year.
#
# The circuit-breaker cap amount is not in exports before 2024: the 2021 to 2023
# records are 9,067 chars and the 2016 to 2020 ones shorter. Inspection refuses such an
# export (predates_circuit_breaker).
#
# The property's own address (positions are 1-based and inclusive): the prefix, street and
# suffix are at 1040-1049, 1050-1099 and 1100-1109, the city at 1110-1139, the ZIP at
# 1140-1149, the number at 4460-4474 and the unit at 4475-4479. A number can be text, such
# as 100-A or 100 1/2. In the 2024 and 2025 exports nearly every real property has neither
# city nor ZIP.
#
# latitude/longitude/living_area/year_built/class_code come from the shapefile (see
# load_brazos_gis; enrich_brazos_address_points fills the first three for homes that it leaves
# out), and so does state_class, although this file has state codes too:
# improvement, land and personal property at 2732-2761 (1-based, inclusive), 10 characters
# each.
#
# circuit_breaker_cap_amount stays last because it ends furthest:
# PacsFileDescription.minimum_length reads the last field's end.
INFO_LAYOUT: tuple[FieldSpec, ...] = (
    FieldSpec("prop_id", 0, 12, _text),
    FieldSpec("property_type", 12, 17, _text),
    FieldSpec("tax_year", 17, 22, _int_or_none),
    FieldSpec("owner_name", 608, 678, _text),
    FieldSpec("mailing_address", 753, 873, _text),
    FieldSpec("mailing_city", 873, 923, _text),
    FieldSpec("mailing_state", 923, 925, _text),
    FieldSpec("mailing_zip5", 978, 983, _text),
    FieldSpec("mailing_zip4", 983, 987, _text),
    FieldSpec("situs_prefix", 1039, 1049, _text),
    FieldSpec("situs_street", 1049, 1099, _text),
    FieldSpec("situs_suffix", 1099, 1109, _text),
    FieldSpec("situs_city", 1109, 1139, _text),
    FieldSpec("situs_zip", 1139, 1149, _text),
    FieldSpec("land_homestead_value", 1795, 1810, _money_flat),
    FieldSpec("land_non_homestead_value", 1810, 1825, _money_flat),
    FieldSpec("improvement_homestead_value", 1825, 1840, _money_flat),
    FieldSpec("improvement_non_homestead_value", 1840, 1855, _money_flat),
    FieldSpec("homestead_cap_amount", 1930, 1945, _money_flat),
    FieldSpec("total_value", 4213, 4227, _money_flat),
    FieldSpec("situs_number", 4459, 4474, _text),
    FieldSpec("situs_unit", 4474, 4479, _text),
    FieldSpec("circuit_breaker_cap_amount", 9067, 9082, _money_flat),
)


def predates_circuit_breaker(record_length: int) -> bool:
    """Whether APPRAISAL_INFO.TXT records of this length end before the circuit-breaker cap
    amount but hold every other field, as those of the exports before 2024 do."""
    *older_fields, circuit_breaker = INFO_LAYOUT
    return max(field.end for field in older_fields) <= record_length <= circuit_breaker.start


def _component_total(first: Decimal | None, second: Decimal | None) -> Decimal | None:
    """Both components added together, or None when either is missing."""
    if first is None or second is None:
        return None
    return _UNTRAPPED.add(first, second)


#: The property's street address in INFO_LAYOUT, in the order its parts are written.
_SITUS_ADDRESS_PARTS = (
    "situs_number",
    "situs_prefix",
    "situs_street",
    "situs_suffix",
    "situs_unit",
)

#: ``ddddd`` or ``ddddd-dddd``. BCAD writes 00000 or 0 for a ZIP it does not know.
_KNOWN_ZIP_RE = re.compile(r"(?!00000)[0-9]{5}(-[0-9]{4})?")


def parse_info_line(line: str) -> dict[str, Any]:
    data = parse_fixed_width(line, INFO_LAYOUT)
    address_parts = [data.pop(name) for name in _SITUS_ADDRESS_PARTS]
    data["situs_address"] = " ".join(part for part in address_parts if part)
    # Not a cast in INFO_LAYOUT: malformed_numeric_fields takes any cast but _text for a number.
    if not _KNOWN_ZIP_RE.fullmatch(data["situs_zip"]):
        data["situs_zip"] = ""
    zip5 = data.pop("mailing_zip5", "") or ""
    zip4 = data.pop("mailing_zip4", "") or ""
    data["mailing_zip"] = f"{zip5}-{zip4}" if zip5 and zip4 else zip5
    data["land_value"] = _component_total(
        data.pop("land_homestead_value"), data.pop("land_non_homestead_value")
    )
    data["improvement_value"] = _component_total(
        data.pop("improvement_homestead_value"), data.pop("improvement_non_homestead_value")
    )
    return data


@dataclass(frozen=True)
class PacsFileDescription:
    """Single statement of one certified PACS file."""

    filename: str
    layout: tuple[FieldSpec, ...]
    required_fields: tuple[str, ...]
    identity_key: tuple[str, ...]
    parse_fn: Callable[[str], Mapping[str, Any]]

    @property
    def minimum_length(self) -> int:
        """Minimum line length required to cover the layout's last field.

        Relies on each layout listing its furthest-ending field last.
        """
        return self.layout[-1].end


INFO_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_INFO.TXT",
    layout=INFO_LAYOUT,
    required_fields=("prop_id",),
    identity_key=("prop_id",),
    parse_fn=parse_info_line,
)
LAND_DETAIL_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_LAND_DETAIL.TXT",
    layout=LAND_DETAIL_LAYOUT,
    required_fields=("prop_id",),
    identity_key=("prop_id", "land_seq"),
    parse_fn=parse_land_detail_line,
)
IMPROVEMENT_INFO_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_IMPROVEMENT_INFO.TXT",
    layout=IMPROVEMENT_INFO_LAYOUT,
    required_fields=("prop_id", "imp_id"),
    identity_key=("prop_id", "imp_id"),
    parse_fn=parse_improvement_info_line,
)
IMPROVEMENT_DETAIL_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_IMPROVEMENT_DETAIL.TXT",
    layout=IMPROVEMENT_DETAIL_LAYOUT,
    required_fields=("prop_id", "imp_id"),
    identity_key=("prop_id", "imp_id", "detail_seq"),
    parse_fn=parse_improvement_detail_line,
)
IMPROVEMENT_DETAIL_ATTR_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_IMPROVEMENT_DETAIL_ATTR.TXT",
    layout=IMPROVEMENT_DETAIL_ATTR_LAYOUT,
    required_fields=("prop_id", "imp_id"),
    identity_key=("prop_id", "imp_id", "detail_seq", "attribute_type", "attribute_value"),
    parse_fn=parse_improvement_detail_attr_line,
)
ENTITY_INFO_DESCRIPTION = PacsFileDescription(
    filename="APPRAISAL_ENTITY_INFO.TXT",
    layout=ENTITY_INFO_LAYOUT,
    required_fields=("prop_id", "tax_unit_code"),
    identity_key=("prop_id", "tax_unit_code"),
    parse_fn=parse_entity_info_line,
)

# Declared in the preflight and inspection pass order.
PACS_FILE_DESCRIPTIONS: tuple[PacsFileDescription, ...] = (
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    ENTITY_INFO_DESCRIPTION,
)
