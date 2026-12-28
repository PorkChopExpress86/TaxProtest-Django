"""What this county knows about particular Brazoria taxing units.

``NON_LEVYING_UNITS`` lists the units that levy no ad valorem tax (ADR-0019). Each
entry needs source evidence that the unit levies nothing. A unit missing from the
list still needs an adopted rate, so a new zone surfaces as a missing rate rather
than being assumed to levy nothing.

``whole_property_rank`` picks the unit whose values cover a whole property.
"""

from collections.abc import Mapping
from decimal import Decimal

_REINVESTMENT_ZONE = (
    "Tax increment reinvestment zone: it levies no tax; participating units' rates apply"
)
_WILL_NOT_COLLECT = "BCAD's adopted-rate workbook publishes this unit's rate as 'Will not Collect'"

# Evidence from BCAD's certified entity rows and 2026 adopted-rate workbook.
NON_LEVYING_UNITS: Mapping[str, str] = {
    "CAD": "Appraisal district: funded by the taxing units, it levies no tax",
    "TIF1": _REINVESTMENT_ZONE,
    "TIF2": _REINVESTMENT_ZONE,
    "NAV": _WILL_NOT_COLLECT,  # Port Freeport Navigation District
    "M38": _WILL_NOT_COLLECT,
    "M48": _WILL_NOT_COLLECT,
    "M49": _WILL_NOT_COLLECT,
    "M67": _WILL_NOT_COLLECT,
    "M90": _WILL_NOT_COLLECT,
}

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
