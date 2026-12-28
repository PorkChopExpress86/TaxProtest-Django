"""Why a win at the comparable median would, or would not, lower this year's taxable value.

Texas caps how fast a property's taxed value can rise, so a home can be taxed on less than
its market value. A lower market value then changes nothing this year. ``explain_cap`` picks
the one case that applies and words it; the page, CSV and PDF only print the text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

from counties.common.cap_status import circuit_breaker_in_force
from counties.common.contracts import ValueBasis
from counties.common.tax_impact import TaxImpactResult

CENT = Decimal("0.01")
ONE_HUNDRED = Decimal("100")


class CapCase(StrEnum):
    """How a win at the comparable median relates to the value a property is taxed on."""

    #: A value the comparison needs is not on the property record.
    MISSING = "missing"
    #: The comparables give no median value.
    NO_TARGET = "no_target"
    #: The median is not below market value, so there is no reduction to win.
    ALREADY_BELOW = "already_below"
    #: The median is below the taxed value, so a win lowers it.
    DIRECT = "direct"
    #: A win changes nothing on the property record's taxed value, but one or more units tax a
    #: higher one.
    UNITS_DIFFER = "units_differ"
    #: The median is not below the taxed value, in a county whose comparables carry capped values.
    NOT_BELOW_TAXED_VALUE = "not_below_taxed_value"
    #: The taxed value is below market, but the history does not show which cap holds it there.
    CAP_NOT_KNOWN = "cap_not_known"
    #: The median is not below the most the cap allows next year, so a win changes neither year.
    COSMETIC = "cosmetic"
    #: The cap blocks a win this year, but the lower market value may matter next year.
    BLOCKED = "blocked"


# Every sentence is plain ASCII with no apostrophe: the PDF replaces other characters and the
# page escapes apostrophes. Each text, with any added sentence, must fit four PDF lines.
_CAP_HOLDS = (
    "A cap already holds the taxed value below market, so a win at the comparable median would "
    "not lower the taxable value for this year."
)
_TEXT = {
    CapCase.MISSING: (
        "A win cannot be related to the taxable value for this year, because the property "
        "record has no market or taxed value."
    ),
    CapCase.NO_TARGET: (
        "A win cannot be related to the taxable value for this year, because the comparables "
        "give no median value."
    ),
    CapCase.ALREADY_BELOW: (
        "The comparable median is not below the market value, so the comparables do not "
        "support a reduction."
    ),
    CapCase.DIRECT: (
        "A win at the comparable median would lower the taxable value for this year, before "
        "exemptions."
    ),
    CapCase.UNITS_DIFFER: (
        "The tax records for one or more taxing units use a higher value than the property "
        "record, so a win at the comparable median may lower the tax for those units. Confirm "
        "the current values with the appraisal district."
    ),
    CapCase.NOT_BELOW_TAXED_VALUE: (
        "The comparable median is not below the value this property is already taxed on, so a "
        "win at that median would not lower the taxable value for this year."
    ),
    CapCase.CAP_NOT_KNOWN: (
        "This property is already taxed on a value below market. A win at the comparable "
        "median would not lower the taxable value for this year."
    ),
    CapCase.COSMETIC: (
        f"{_CAP_HOLDS} It is not expected to change it next year either, because the median is "
        "not below the most the cap allows. New improvements can raise that limit."
    ),
    CapCase.BLOCKED: _CAP_HOLDS,
}
_MAY_LIMIT_NEXT_YEAR = "It may limit the increase next year."
_CAP_ENDS = "It may matter next year, because the 20% cap ends after {year} under current law."
_COUNTY_REPORTS_CAP = "County records show that a value cap lowered that value."
_NO_TAX_SAVING = (
    "Exemptions, rounding or a different value in the tax records leave no estimated tax saving."
)
_MEDIAN_TAX_IGNORES_THIS = (
    "The tax shown at the median ignores this, so the bill would stay at the current amount."
)
#: The full sentence would push the longest text, Cosmetic, onto a fifth PDF line.
_MEDIAN_TAX_IGNORES_THIS_SHORT = "The median tax shown ignores it."


@dataclass(frozen=True)
class CapExplanation:
    """The case a report states, and the text every surface prints for it."""

    case: CapCase
    text: str


def _explanation(case: CapCase, *added: str) -> CapExplanation:
    return CapExplanation(case, " ".join([_TEXT[case], *added]))


def to_the_cent(value: Decimal | float | None) -> Decimal | None:
    """``value`` to the cent, so a value built from floats can equal a stored one."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _a_unit_falls(tax_impact: TaxImpactResult) -> bool:
    """Whether any taxing unit's taxable value is lower at the median than it is now.

    Read per unit, because the savings total nets a unit that falls against one that rises.
    """
    for unit in tax_impact.per_unit_breakdown:
        current, median = unit["current_taxable_value"], unit["median_taxable_value"]
        if isinstance(current, Decimal) and isinstance(median, Decimal) and median < current:
            return True
    return False


def _report_year_row(
    history: Sequence[Mapping[str, Any]], tax_year: int | None
) -> Mapping[str, Any]:
    """The report year's history row, or an empty one. Never an older year's."""
    report_year = tax_year or max((row["tax_year"] for row in history), default=None)
    return next((row for row in history if row["tax_year"] == report_year), {})


def _known_cap(row: Mapping[str, Any], taxed: Decimal) -> Mapping[str, Any] | None:
    """The row's cap status, when it shows which cap holds ``taxed`` where it is."""
    cap_status = row.get("cap_status")
    if (
        row.get("cap_reported")
        and to_the_cent(row.get("appraised_value")) == taxed
        and cap_status
        and cap_status["status"] == "within_limit"
        and cap_status["limit_percent"] is not None
    ):
        return cap_status
    return None


def explain_cap(
    *,
    target: Decimal | float | None,
    taxed_value: Decimal | float | None,
    market_value: Decimal | float | None,
    value_basis: ValueBasis,
    tax_year: int | None,
    history: Sequence[Mapping[str, Any]],
    tax_impact: TaxImpactResult,
) -> CapExplanation:
    """The first case that matches, in the order below, with its text.

    ``target`` is the comparable median value, which is on the county's ``value_basis`` as its
    comparables are; only a target on a market basis is compared with ``market_value``.
    ``taxed_value`` is the value before exemptions. ``history`` is the rows
    ``evaluate_assessment_history`` returns.
    """
    median, taxed, market = to_the_cent(target), to_the_cent(taxed_value), to_the_cent(market_value)
    # A market value of 0 is a missing one: no median would ever be below it.
    if taxed is None or (value_basis is ValueBasis.MARKET and not market):
        return _explanation(CapCase.MISSING)
    if median is None:
        return _explanation(CapCase.NO_TARGET)
    if value_basis is ValueBasis.MARKET and market is not None and median >= market:
        return _explanation(CapCase.ALREADY_BELOW)
    if median < taxed:
        no_saving = tax_impact.may_show_totals and tax_impact.estimated_savings == 0
        return _explanation(CapCase.DIRECT, *([_NO_TAX_SAVING] if no_saving else []))
    if _a_unit_falls(tax_impact):
        return _explanation(CapCase.UNITS_DIFFER)

    # From here a win leaves this year's taxable value alone, whatever the median tax says.
    median_tax_rises = (
        tax_impact.may_show_totals and tax_impact.median_tax_owed > tax_impact.current_tax_owed
    )
    median_tax_note = [_MEDIAN_TAX_IGNORES_THIS] if median_tax_rises else []
    row = _report_year_row(history, tax_year)
    if value_basis is ValueBasis.CAPPED:
        cap_note = [_COUNTY_REPORTS_CAP] if row.get("cap_reported") else []
        return _explanation(CapCase.NOT_BELOW_TAXED_VALUE, *cap_note, *median_tax_note)

    cap = _known_cap(row, taxed)
    if cap is None:
        return _explanation(CapCase.CAP_NOT_KNOWN, *median_tax_note)
    year = row["tax_year"]
    if cap["cap_type"] == "circuit_breaker" and not circuit_breaker_in_force(year + 1):
        return _explanation(CapCase.BLOCKED, _CAP_ENDS.format(year=year), *median_tax_note)
    ceiling = to_the_cent(taxed * (1 + cap["limit_percent"] / ONE_HUNDRED))
    if ceiling is not None and median >= ceiling:
        short_note = [_MEDIAN_TAX_IGNORES_THIS_SHORT] if median_tax_rises else []
        return _explanation(CapCase.COSMETIC, *short_note)
    return _explanation(CapCase.BLOCKED, _MAY_LIMIT_NEXT_YEAR, *median_tax_note)
