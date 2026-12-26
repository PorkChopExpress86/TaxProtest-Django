"""Translate HCAD source files into database-neutral load rows.

This module is the single source of truth for the three Harris property-data
files. It owns source-column aliases, parsing, filtering, account linkage,
and derived fields. The PostgreSQL COPY and ORM modules are persistence
adapters that consume :class:`RowResult` objects.

Each ``iter_*_rows`` function reads a latin-1, tab-delimited HCAD file with
literal quote handling, then yields rows in the matching ``*_FIELD_ORDER``.
Rows that are intentionally filtered or cannot be linked to a residential
property carry an explicit status rather than being silently discarded.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO, TypeAlias

from counties.harris.residential import is_residential_state_class, normalize_state_class

RowValue: TypeAlias = str | int | float | bool | None


class FixtureLookup(Protocol):
    """The fixture-derived counts needed while translating building rows."""

    def get_bedroom_count(self, account_number: str, building_number: int) -> int: ...

    def get_bathroom_count(self, account_number: str, building_number: int) -> float: ...

    def get_fixtures(self, account_number: str, building_number: int) -> Mapping[str, float]: ...


@dataclass(frozen=True)
class RowResult:
    """One translated row for either persistence adapter.

    ``values`` match ``field_names`` in order and contain database-neutral
    Python values. ``skip`` represents an intentional filter and ``invalid``
    means the source row cannot be linked to a residential property or does not
    match its header's layout.
    """

    values: tuple[RowValue, ...]
    field_names: tuple[str, ...]
    skip: bool = False
    invalid: bool = False

    def __post_init__(self) -> None:
        if self.skip and self.invalid:
            raise ValueError("A translated row cannot be both skipped and invalid")
        if not self.skip and not self.invalid and len(self.values) != len(self.field_names):
            raise ValueError("Translated row values must match their field names")

    @property
    def is_loadable(self) -> bool:
        """Return whether this row is ready for a persistence adapter."""
        return not self.skip and not self.invalid

    def as_dict(self) -> dict[str, RowValue]:
        """Return the translated fields keyed by their canonical model names."""
        if not self.is_loadable:
            raise ValueError("Filtered and invalid rows do not have loadable values")
        return dict(zip(self.field_names, self.values, strict=True))


# ---------------------------------------------------------------------------
# Column-source aliases are the union historically accepted by the COPY and
# ORM paths. First match wins, case-insensitively.
# ---------------------------------------------------------------------------

REAL_ACCT_SOURCES: dict[str, list[str]] = {
    "account_number": ["acct", "account_num", "account_number", "account"],
    "owner_name": ["mailto", "owner_name", "owner"],
    "street_number": ["str_num", "site_addr_num"],
    "street_name": ["str", "site_addr_street"],
    "street_suffix": ["str_sfx"],
    "site_addr_1": ["site_addr_1", "site_addr"],
    "city": ["site_addr_2", "situs_city", "city"],
    "zipcode": ["site_addr_3", "zip", "zip_code"],
    "state_class": ["state_class"],
    "value": ["tot_appr_val", "mkt_val"],
    "assessed_value": ["assessed_val"],
    "building_area": ["bld_ar", "bldg_ar"],
    "land_area": ["land_ar"],
}

BUILDING_RES_SOURCES: dict[str, list[str]] = {
    "account_number": ["acct"],
    "building_number": ["bld_num"],
    "building_type": ["imprv_type"],
    "building_style": ["building_style_code"],
    "building_class": ["bldg_class"],
    "quality_code": ["qa_cd"],
    "condition_code": ["cndtn_cd"],
    "year_built": ["date_erected"],
    "year_remodeled": ["yr_remodel"],
    "effective_year": ["eff_yr"],
    "heat_area": ["heat_ar"],
    "base_area": ["base_ar"],
    "gross_area": ["gross_ar"],
    "stories": ["sty"],
    "foundation_type": ["foundation"],
    "exterior_wall": ["exterior_wall"],
    "roof_cover": ["roof_cover"],
    "roof_type": ["roof_typ"],
    "bedrooms": ["bed_rm"],
    "full_baths": ["full_bath"],
    "half_baths": ["half_bath"],
    "fireplaces": ["fireplace"],
}

EXTRA_FEATURES_SOURCES: dict[str, list[str]] = {
    "account_number": ["acct"],
    "feature_number": ["bld_num"],
    "feature_code": ["cd"],
    "feature_description": ["l_dscr", "dscr"],
    "quantity": ["count", "units"],
    "length": ["length"],
    "width": ["width"],
    "quality_code": ["grade"],
    "condition_code": ["cond_cd"],
    "year_built": ["act_yr"],
    "value": ["uts", "asd_val"],
    "area": ["area"],
}


# Field order for each file type — matches the model's column order
# (excluding id, timestamps, and auto-managed fields which the loader
# or the database supplies).

PROPERTY_FIELD_ORDER = (
    "account_number",
    "address",
    "city",
    "zipcode",
    "owner_name",
    "value",
    "assessed_value",
    "building_area",
    "land_area",
    "state_class",
    "is_residential",
    "is_data_ready",
    "street_number",
    "street_name",
    "source_url",
    "parcel_id",
)

BUILDING_FIELD_ORDER = (
    "property_id",
    "account_number",
    "building_number",
    "building_type",
    "building_style",
    "building_class",
    "quality_code",
    "condition_code",
    "year_built",
    "year_remodeled",
    "effective_year",
    "heat_area",
    "base_area",
    "gross_area",
    "stories",
    "foundation_type",
    "exterior_wall",
    "roof_cover",
    "roof_type",
    "bedrooms",
    "bathrooms",
    "half_baths",
    "fireplaces",
    "is_active",
)

EXTRA_FEATURE_FIELD_ORDER = (
    "property_id",
    "account_number",
    "feature_number",
    "feature_code",
    "feature_description",
    "quantity",
    "area",
    "length",
    "width",
    "quality_code",
    "condition_code",
    "year_built",
    "value",
    "is_active",
    "source_ordinal",
)


# ---------------------------------------------------------------------------
# Canonical type coercers
# ---------------------------------------------------------------------------


def coerce_str(value: str | None, maxlen: int | None = None) -> str:
    """Trim and optionally cap a string field."""
    if not value:
        return ""
    s = value.strip()
    if maxlen is not None:
        s = s[:maxlen]
    return s


def coerce_int(value: str | None) -> int | None:
    """Parse an int from a string, returning None on failure."""
    if not value:
        return None
    try:
        return int(float(value.strip()))
    except (ValueError, TypeError):
        return None


def coerce_decimal(value: str | None) -> float | None:
    """Parse a numeric value, stripping $ and commas, returning None on failure."""
    if not value:
        return None
    v = value.strip().replace("$", "").replace(",", "")
    if not v:
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _open_text(filepath: Path) -> tuple[Iterator[list[str]], TextIO]:
    """Open a HCAD data file as a tab-delimited positional csv.reader."""
    fh = open(filepath, encoding="latin-1", errors="ignore", newline="")
    reader = csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
    return reader, fh


class SourceLayoutError(ValueError):
    """An HCAD file lacks a column its reader cannot run without."""


def iter_dict_rows(path: Path, required: Iterable[str]) -> Iterator[dict[str, str]]:
    """Yield header-keyed rows, failing before the first row if a required column is absent."""
    _, fh = _open_text(path)
    with fh:
        yield from dict_rows(fh, path.name, required)


def dict_rows(stream: TextIO, name: str, required: Iterable[str]) -> Iterator[dict[str, str]]:
    """Yield what ``iter_dict_rows`` does, from the open file that an error calls ``name``."""
    reader = csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
    header = next(reader, [])
    missing = [column for column in required if column not in header]
    if missing:
        raise SourceLayoutError(
            f"{name}: missing required column(s) {', '.join(missing)}; "
            f"header is {', '.join(header) or '(empty)'}"
        )
    for row in reader:
        if row:
            yield dict(zip(header, row, strict=False))


def _resolve_indices(header: list[str], source_names: Mapping[str, list[str]]) -> dict[str, int]:
    """Map each logical field to its column index using the header row."""
    lower_to_idx = {name.lower(): i for i, name in enumerate(header) if name is not None}
    indices: dict[str, int] = {}
    for field_name, candidates in source_names.items():
        for cand in candidates:
            idx = lower_to_idx.get(cand.lower())
            if idx is not None:
                indices[field_name] = idx
                break
    return indices


def _misaligned(row: list[str], header: list[str]) -> bool:
    """A non-blank row whose field count differs from its header cannot be read by position."""
    return len(row) != len(header) and any(value.strip() for value in row)


def _make_getter(idx: Mapping[str, int]):
    """Return a positional accessor for a resolved column-index map."""

    def get(row: list[str], field_name: str) -> str | None:
        i = idx.get(field_name)
        if i is None or i >= len(row):
            return None
        return row[i]

    return get


# ---------------------------------------------------------------------------
# PropertyRecord (real_acct.txt)
# ---------------------------------------------------------------------------


def iter_property_rows(filepath: Path) -> Iterator[RowResult]:
    """Yield RowResults for residential PropertyRecord rows from real_acct.txt.

    Non-residential rows and rows with blank account numbers are yielded
    with ``skip=True`` so callers can count them.
    """
    reader, fh = _open_text(filepath)
    field_names = PROPERTY_FIELD_ORDER
    try:
        header = next(reader, None)
        if header is None:
            return
        idx = _resolve_indices(header, REAL_ACCT_SOURCES)
        get = _make_getter(idx)

        for row in reader:
            if _misaligned(row, header):
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue
            acct = coerce_str(get(row, "account_number"), 20)
            if not acct:
                yield RowResult(values=(), field_names=field_names, skip=True)
                continue

            state_class = coerce_str(normalize_state_class(get(row, "state_class")), 10)
            if not is_residential_state_class(state_class):
                yield RowResult(values=(), field_names=field_names, skip=True)
                continue

            street_num = coerce_str(get(row, "street_number"), 16)
            street_name_base = coerce_str(get(row, "street_name"))
            street_suffix = coerce_str(get(row, "street_suffix"))
            street_name = (
                f"{street_name_base} {street_suffix}".strip() if street_suffix else street_name_base
            )
            street_name = coerce_str(street_name, 128)
            site_addr = coerce_str(get(row, "site_addr_1"), 255)
            address = site_addr or f"{street_num} {street_name}".strip()

            values = (
                acct,
                address[:255],
                coerce_str(get(row, "city"), 100),
                coerce_str(get(row, "zipcode"), 20),
                coerce_str(get(row, "owner_name"), 255),
                coerce_decimal(get(row, "value")),
                coerce_decimal(get(row, "assessed_value")),
                coerce_decimal(get(row, "building_area")),
                coerce_decimal(get(row, "land_area")),
                state_class,
                True,  # is_residential
                False,  # is_data_ready
                street_num,
                street_name,
                "",  # source_url
                "",  # parcel_id
            )
            yield RowResult(values=values, field_names=field_names)
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# BuildingDetail (building_res.txt)
# ---------------------------------------------------------------------------


def iter_building_rows(
    filepath: Path,
    account_map: Mapping[str, int],
    fixtures_aggregator: FixtureLookup,
) -> Iterator[RowResult]:
    """Yield RowResults for BuildingDetail rows from building_res.txt.

    ``account_map`` maps account numbers to PropertyRecord ids (residential
    only). ``fixtures_aggregator`` supplies bedroom/bathroom counts pre-loaded
    from fixtures.txt. Rows whose account is not in ``account_map`` are
    yielded with ``invalid=True``.
    """
    reader, fh = _open_text(filepath)
    field_names = BUILDING_FIELD_ORDER
    try:
        header = next(reader, None)
        if header is None:
            return
        idx = _resolve_indices(header, BUILDING_RES_SOURCES)
        get = _make_getter(idx)

        for row in reader:
            if _misaligned(row, header):
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue
            acct = coerce_str(get(row, "account_number"), 20)
            if not acct:
                yield RowResult(values=(), field_names=field_names, skip=True)
                continue

            property_id = account_map.get(acct)
            if property_id is None:
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue

            bnum = coerce_int(get(row, "building_number"))
            if bnum is None:
                bnum = 1

            # Fixtures-based bed/bath resolution
            bedroom_count = fixtures_aggregator.get_bedroom_count(acct, bnum)
            if bedroom_count > 0:
                bedrooms_val = bedroom_count
            else:
                bedrooms_val = coerce_int(get(row, "bedrooms"))

            bathroom_count = fixtures_aggregator.get_bathroom_count(acct, bnum)
            if bathroom_count > 0:
                bathrooms_val = bathroom_count
            else:
                full = coerce_decimal(get(row, "full_baths")) or 0
                half = coerce_int(get(row, "half_baths")) or 0
                total = full + half * 0.5
                bathrooms_val = total if total > 0 else None

            fixtures = fixtures_aggregator.get_fixtures(acct, bnum)
            half_bath_count = int(fixtures["half_baths"])
            if half_bath_count > 0:
                half_baths_val = half_bath_count
            else:
                half_baths_val = coerce_int(get(row, "half_baths"))

            values = (
                property_id,
                acct,
                bnum,
                coerce_str(get(row, "building_type"), 10),
                coerce_str(get(row, "building_style"), 10),
                coerce_str(get(row, "building_class"), 10),
                coerce_str(get(row, "quality_code"), 10),
                coerce_str(get(row, "condition_code"), 10),
                coerce_int(get(row, "year_built")),
                coerce_int(get(row, "year_remodeled")),
                coerce_int(get(row, "effective_year")),
                coerce_decimal(get(row, "heat_area")),
                coerce_decimal(get(row, "base_area")),
                coerce_decimal(get(row, "gross_area")),
                coerce_decimal(get(row, "stories")),
                coerce_str(get(row, "foundation_type"), 10),
                coerce_str(get(row, "exterior_wall"), 10),
                coerce_str(get(row, "roof_cover"), 10),
                coerce_str(get(row, "roof_type"), 10),
                bedrooms_val,
                bathrooms_val,
                half_baths_val,
                coerce_int(get(row, "fireplaces")),
                True,  # is_active
            )
            yield RowResult(values=values, field_names=field_names)
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# ExtraFeature (extra_features.txt / extra_features_detail*.txt)
# ---------------------------------------------------------------------------


def iter_extra_feature_rows(
    filepath: Path,
    account_map: Mapping[str, int],
    *,
    ordinals: MutableMapping[tuple[str, str, int], int] | None = None,
) -> Iterator[RowResult]:
    """Yield RowResults for ExtraFeature rows from extra_features.txt.

    ``account_map`` maps account numbers to PropertyRecord ids (residential
    only). Rows whose account is not in ``account_map`` are yielded with
    ``invalid=True``.

    ``ordinals`` counts the loadable rows seen for each (account, code, number);
    pass the same mapping for every file of one logical dataset so a feature's
    ``source_ordinal`` continues across them.
    """
    if ordinals is None:
        ordinals = {}
    reader, fh = _open_text(filepath)
    field_names = EXTRA_FEATURE_FIELD_ORDER
    try:
        header = next(reader, None)
        if header is None:
            return
        idx = _resolve_indices(header, EXTRA_FEATURES_SOURCES)
        get = _make_getter(idx)

        for row in reader:
            if _misaligned(row, header):
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue
            acct = coerce_str(get(row, "account_number"), 20)
            if not acct:
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue

            property_id = account_map.get(acct)
            if property_id is None:
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue

            feature_number = coerce_int(get(row, "feature_number"))
            feature_code = coerce_str(get(row, "feature_code"), 10)
            if feature_number is None or not feature_code:
                yield RowResult(values=(), field_names=field_names, invalid=True)
                continue
            identity = (acct, feature_code, feature_number)
            ordinals[identity] = ordinals.get(identity, 0) + 1

            values = (
                property_id,
                acct,
                feature_number,
                feature_code,
                coerce_str(get(row, "feature_description"), 255),
                coerce_decimal(get(row, "quantity")),
                coerce_decimal(get(row, "area")),
                coerce_decimal(get(row, "length")),
                coerce_decimal(get(row, "width")),
                coerce_str(get(row, "quality_code"), 10),
                coerce_str(get(row, "condition_code"), 10),
                coerce_int(get(row, "year_built")),
                coerce_decimal(get(row, "value")),
                True,  # is_active
                ordinals[identity],
            )
            yield RowResult(values=values, field_names=field_names)
    finally:
        fh.close()
