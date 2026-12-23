"""Cap-status evaluation for the shared assessment-history report.

Evaluates a year's assessed/appraised value increase against the Texas
homestead cap (Tax Code 23.23, 10%) or circuit-breaker cap (Tax Code 23.231,
20%). Genuinely county-neutral in its math, but the *inputs* it reads are not:
``AssessmentHistory.cap_account`` carries a different vocabulary per county
(see ``COUNTIES_WITH_TYPED_CAP_FLAG`` below), and this module is the one place
that decodes it.

A cap is a rule with a life, not a constant. 23.23 has capped residence
homesteads since long before the 2022 start of our history, but 23.231 was
added by Acts 2023, 88th Leg., 2nd C.S., Ch. 1 (S.B. 2) effective January 1,
2024 and expires December 31, 2026 -- so tax years 2022 and 2023 had no
non-homestead cap at all, and 2027 onward will have none again unless the
legislature revives it. ``circuit_breaker_in_force`` below holds those years.

HCAD's flag says that a cap was applied, not which one, so the cap is chosen
from the tax year and the value (ADR-0006).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from counties.common.tax_models import AssessmentHistory

TEN_PERCENT_CAP = Decimal("10")
TWENTY_PERCENT_CAP = Decimal("20")
ONE_HUNDRED = Decimal("100")
CENT = Decimal("0.01")

#: HCAD's ``Cap_acct`` is a flag, not a presence marker: it is "Y", "N", or
#: "Pending" on every row. "Y" means a cap holds the year's value below market.
#: It doesn't say which: since 2024 it covers both caps. "N" means no cap was
#: applied. "Pending" means HCAD had not set the year's values.
CAP_APPLIED_FLAG = "Y"
NO_CAP_APPLIED_FLAG = "N"

#: Counties whose ``cap_account`` flag is HCAD's own Y/N/Pending vocabulary.
#: Every other county's flag is a *derived* signal -- e.g. Brazos's importer sets
#: "Y" when a year's appraised_value exceeds its assessed_value. Reading a derived
#: flag as if it were HCAD's own would assert a cap result BCAD's export never
#: actually reported -- see evaluate_cap_status below.
COUNTIES_WITH_TYPED_CAP_FLAG = {"harris"}

#: The only tax years Tax Code 23.231 governs: it took effect January 1, 2024,
#: and 23.231(k) expires it December 31, 2026.
CIRCUIT_BREAKER_YEARS = range(2024, 2027)

#: HCAD rounds a cap's limit down to a whole dollar.
ONE_DOLLAR = Decimal("1")


def circuit_breaker_in_force(tax_year: int) -> bool:
    """Whether Tax Code 23.231's 20% circuit-breaker cap exists for ``tax_year``."""
    return tax_year in CIRCUIT_BREAKER_YEARS


def reports_cap(entry: AssessmentHistory) -> bool:
    """Whether the county reports that a cap lowered this year's value.

    ``cap_account`` means this in every county, however the county came by it. It never says
    which cap: only ``evaluate_cap_status`` names one, and not for every county.
    """
    return str(entry.cap_account or "").strip().upper() == CAP_APPLIED_FLAG


def _percent_change(current: Decimal | None, prior: Decimal | None) -> Decimal | None:
    if current is None or prior is None or prior <= 0:
        return None
    return ((current - prior) / prior * ONE_HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)


def _money(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _cap_limit(prior_value: Decimal, limit_percent: Decimal, new_construction: Decimal) -> Decimal:
    """The most a cap lets a property be appraised at, before any rounding."""
    return prior_value * (1 + limit_percent / ONE_HUNDRED) + new_construction


def _applicable_cap(
    entry: AssessmentHistory, prior_value: Decimal | None
) -> tuple[str, Decimal | None]:
    """Which Texas cap was applied to this row's value, and at what percent.

    Returns ``("homestead", 10)`` or ``("circuit_breaker", 20)`` for a flagged
    row, ``("none", None)`` for a row HCAD says no cap was applied to, and
    ``("unknown", None)`` when the row doesn't show which cap was applied, if any.

    A flagged row's cap is the one whose limit its appraised value sits on: at
    the limit, or less than $1 below it. The 20% limit is considered only while
    the circuit breaker is in force. A value on no limit was held by one other
    than those computed here, and a very small value can sit on both, so neither
    names a cap.

    Only meaningful for counties in ``COUNTIES_WITH_TYPED_CAP_FLAG`` -- callers
    must check that first.
    """
    flag = str(entry.cap_account or "").strip().upper()
    if flag == NO_CAP_APPLIED_FLAG:
        return "none", None
    if not reports_cap(entry):
        return "unknown", None

    # The assessed value is no substitute here: for a flagged row it is usually market value.
    value = entry.appraised_value
    if value is None or prior_value is None or prior_value <= 0:
        return "unknown", None
    new_construction = entry.new_construction_value or Decimal("0")
    caps = [("homestead", TEN_PERCENT_CAP)]
    if circuit_breaker_in_force(entry.tax_year):
        caps.append(("circuit_breaker", TWENTY_PERCENT_CAP))
    matches = [
        (cap_type, percent)
        for cap_type, percent in caps
        if 0 <= _cap_limit(prior_value, percent, new_construction) - value < ONE_DOLLAR
    ]
    return matches[0] if len(matches) == 1 else ("unknown", None)


def _no_limit_result(cap_type: str, increase_percent: Decimal | None) -> dict[str, Any]:
    """A row no limit is attached to, distinguishing the two reasons why.

    ``"none"`` is a finding: no cap was applied that year, so there is nothing
    for the value to be over. ``"unknown"`` is an absence of evidence: a cap may
    well have been applied, but this row doesn't show which. Both keep the
    county-neutral ``increase_percent``, which is real data either way.
    """
    status, label = (
        ("not_applicable", "No cap applied") if cap_type == "none" else ("unknown", "Needs review")
    )
    return {
        "status": status,
        "label": label,
        "cap_type": cap_type,
        "limit_percent": None,
        "increase_percent": increase_percent,
        "allowed_value": None,
        "overage": None,
    }


def evaluate_cap_status(
    current: AssessmentHistory,
    prior: AssessmentHistory | None = None,
    *,
    has_typed_cap_flag: bool | None = None,
) -> dict[str, Any]:
    """Evaluate assessed/appraised value increase against Texas cap thresholds.

    A county with a typed cap flag reports whether a cap was applied, and
    ``_applicable_cap`` chooses which one from the tax year and the value. For any
    other county this returns an honest "unknown" cap type with no asserted
    limit_percent/allowed_value/overage.
    """
    prior_value = current.prior_appraised_value or (prior.appraised_value if prior else None)
    if prior_value is None and prior:
        prior_value = prior.assessed_value

    current_value = current.appraised_value or current.assessed_value
    market_value = current.market_value
    new_construction = current.new_construction_value or Decimal("0")
    increase_percent = _percent_change(current_value, prior_value)

    is_typed = (
        has_typed_cap_flag
        if has_typed_cap_flag is not None
        else (current.county in COUNTIES_WITH_TYPED_CAP_FLAG)
    )
    if not is_typed:
        return _no_limit_result("unknown", increase_percent)

    cap_type, limit_percent = _applicable_cap(current, prior_value)
    # A cap is only ever named from both values, so the last two checks just narrow their types.
    if limit_percent is None or current_value is None or prior_value is None:
        return _no_limit_result(cap_type, increase_percent)

    allowed_by_cap = _cap_limit(prior_value, limit_percent, new_construction)
    allowed_value = (
        min(allowed_by_cap, market_value) if market_value is not None else allowed_by_cap
    )
    allowed_value = _money(allowed_value)
    overage = _money(current_value - allowed_value) if allowed_value is not None else None
    status = "over_limit" if overage is not None and overage > 0 else "within_limit"

    return {
        "status": status,
        "label": "Over cap" if status == "over_limit" else "Within cap",
        "cap_type": cap_type,
        "limit_percent": limit_percent,
        "increase_percent": increase_percent,
        "allowed_value": allowed_value,
        "overage": overage,
    }
