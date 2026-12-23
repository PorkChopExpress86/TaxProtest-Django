"""What this county knows about particular Brazos taxing units.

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

# Units on BCAD certified entity rows that the BCAD adopted-rates page never lists.
NON_LEVYING_UNITS: Mapping[str, str] = {
    "CAD": "Appraisal district: funded by the taxing units, it levies no tax",
    "ZRFND": "BCAD refund entity: not a taxing unit, it levies no tax",
    "TZ19C": _REINVESTMENT_ZONE,  # CS TAX INCREMENT ZONE#19 CSMD-E
    "TZ21B": _REINVESTMENT_ZONE,  # BRYAN TAX INCREMENT ZONE #21
    "TZ22B": _REINVESTMENT_ZONE,  # BRYAN TAX INCREMENT ZONE #22
}

# The units that cover all of every property, the preferred one first: the appraisal
# district, then Brazos County. Any other may cover part of a property, and its row in
# APPRAISAL_ENTITY_INFO.TXT then holds the values of that part only (#311).
_WHOLE_PROPERTY_UNITS = ("CAD", "G1")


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
