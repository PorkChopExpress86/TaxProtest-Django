"""What this county knows about particular Brazoria taxing units.

``non_levying_units(year)`` lists the units that levy no ad valorem tax for a tax
year (ADR-0019). Each entry needs source evidence that the unit levies nothing. A
unit missing from the list still needs an adopted rate, so a new zone surfaces as
a missing rate rather than being assumed to levy nothing.

``whole_property_rank`` picks the unit whose values cover a whole property.
"""

from collections.abc import Mapping
from decimal import Decimal

_REINVESTMENT_ZONE = (
    "Tax increment reinvestment zone: it levies no tax; participating units' rates apply"
)
_WILL_NOT_COLLECT = "BCAD's adopted-rate workbook publishes this unit's rate as 'Will not Collect'"
_APPRAISAL_DISTRICT = "Appraisal district: funded by the taxing units, it levies no tax"

_COMMON_NON_LEVYING: Mapping[str, str] = {
    "CAD": _APPRAISAL_DISTRICT,
    "TIF1": _REINVESTMENT_ZONE,
    "TIF2": _REINVESTMENT_ZONE,
}

# Units BCAD's annual workbook marks "Will not Collect" for that year. A unit can
# collect in one year and not another, so the evidence is kept by tax year.
_WILL_NOT_COLLECT_BY_YEAR: dict[int, tuple[str, ...]] = {
    2025: ("NAV", "M38", "M48", "M49", "M67", "M90", "M76"),
    2026: ("NAV", "M38", "M48", "M49", "M67", "M90"),
}

#: Compatibility snapshot for the latest year; callers should use non_levying_units(year).
NON_LEVYING_UNITS: Mapping[str, str] = {
    **_COMMON_NON_LEVYING,
    **{code: _WILL_NOT_COLLECT for code in _WILL_NOT_COLLECT_BY_YEAR[2026]},
}


def non_levying_units(tax_year: int | None) -> Mapping[str, str]:
    """The evidence-backed non-levying units for ``tax_year``."""
    codes = _WILL_NOT_COLLECT_BY_YEAR.get(tax_year or 0, ())
    return {**_COMMON_NON_LEVYING, **{code: _WILL_NOT_COLLECT for code in codes}}


# The units that cover all of every property, the preferred one first: the appraisal
# district, then Brazoria County (GBC). Any other may cover part of a property, and
# its row in APPRAISAL_ENTITY_INFO.TXT then holds the values of that part only.
_WHOLE_PROPERTY_UNITS = ("CAD", "GBC")


def whole_property_rank(
    tax_unit_code: str, assessed_value: Decimal | None
) -> tuple[bool, int, Decimal]:
    """Rank one entity row of a property; the highest-ranked holds the whole property's values.

    The appraisal district's row ranks above the county's, and both above any other. Rows
    that are neither rank by assessed value, because a unit that covers only part of the
    property normally has less than one that covers all of it. A row without an assessed
    value ranks below every row that has one.
    """
    if tax_unit_code in _WHOLE_PROPERTY_UNITS:
        preference = len(_WHOLE_PROPERTY_UNITS) - _WHOLE_PROPERTY_UNITS.index(tax_unit_code)
    else:
        preference = 0
    return assessed_value is not None, preference, assessed_value or Decimal(0)
