"""Texas statutory property-tax assessment history and tax impact evaluation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from counties.common.cap_explanation import to_the_cent
from counties.common.cap_status import evaluate_cap_status, reports_cap
from counties.common.tax_impact import TaxImpactResult
from counties.common.tax_models import AssessmentHistory

ONE_HUNDRED = Decimal("100")
PERCENT = Decimal("0.01")

#: The history column that holds a county's value after any cap.
CappedValueField = Literal["appraised_value", "assessed_value"]


def year_over_year_percent(current: Any, prior: Any) -> Decimal | None:
    """Percentage change between two assessed values, rounded to two places."""
    if current is None or not prior:
        return None
    return ((Decimal(current) - Decimal(prior)) / Decimal(prior) * ONE_HUNDRED).quantize(
        PERCENT, rounding=ROUND_HALF_UP
    )


def history_availability_notice(
    history: Sequence[Mapping[str, Any]], source_year: int | None
) -> str:
    """Name the assessment history gaps in the five years ending with ``source_year``.

    A missing year older than the earliest assessed year is a gap only when its row says its
    coverage is unavailable. Otherwise the property may not have existed yet.
    """
    years = {row["tax_year"] for row in history if row.get("assessed_value") is not None}
    if not years:
        return "Assessment history unavailable. Qualified property evidence remains available."
    latest = source_year or max(years)
    unavailable = {
        row["tax_year"] for row in history if row.get("coverage_status") == "unavailable"
    }
    gaps = [
        year
        for year in range(latest - 4, latest + 1)
        if year not in years and (year > min(years) or year in unavailable)
    ]
    return "Assessment history gaps: " + ", ".join(map(str, gaps)) if gaps else ""


def _differ(published: Any, stored: Any) -> bool:
    """Whether two values are both on record and unequal to the cent. Zero is a value."""
    if published is None or stored is None:
        return False
    return to_the_cent(published) != to_the_cent(stored)


def history_difference_notice(
    history: Sequence[Mapping[str, Any]],
    source_year: int | None,
    *,
    market_value: Any,
    taxed_value: Any,
) -> str:
    """Name an assessment history difference in ``source_year``, or return ``""``.

    ``market_value`` and ``taxed_value`` are the published property record's; a county that
    records no market value gives ``None``. Harris keeps market value in the history's
    ``assessed_value``, so that is what ``market_value`` is compared with. The history's own
    ``market_value`` is on no page. Without a recorded source year nothing is compared, because
    the newest row may belong to another year. A row with no assessed value is a gap, not a
    difference.
    """
    row = next((row for row in history if row["tax_year"] == source_year), None)
    if row is None or row.get("assessed_value") is None:
        return ""
    if not (
        _differ(market_value, row["assessed_value"])
        or _differ(taxed_value, row.get("capped_value"))
    ):
        return ""
    return (
        f"The {source_year} values in the assessment history differ from the property values "
        "used in this report. Confirm the current values with the appraisal district."
    )


def _capped_increase_percent(
    entry: AssessmentHistory,
    prior: AssessmentHistory | None,
    capped_value_field: CappedValueField | None,
    cap_status: Mapping[str, Any],
) -> Decimal | None:
    """The yearly change in the capped value, or ``None`` when either year has none.

    The cap status already measures the appraised value's change, but it falls back to assessed
    values, which can be market values. Such a change is not one in the capped value.
    """
    if capped_value_field is None:
        return None
    if capped_value_field == "assessed_value":
        return year_over_year_percent(entry.assessed_value, prior.assessed_value if prior else None)
    prior_value = entry.prior_appraised_value or (prior.appraised_value if prior else None)
    return cap_status["increase_percent"] if entry.appraised_value and prior_value else None


def evaluate_assessment_history(
    county: str,
    account_number: str,
    *,
    limit: int = 5,
    has_typed_cap_flag: bool | None = None,
    capped_value_field: CappedValueField | None = None,
) -> list[dict[str, Any]]:
    """Per-year assessed and capped values, newest first, with YoY changes and cap status.

    ``capped_value_field`` names the column that holds the county's value after any cap. A
    county that names none gets no capped value, rather than one of another kind.
    """
    history = list(
        AssessmentHistory.objects.filter(account_number=account_number, county=county).order_by(
            "-tax_year"
        )[:limit]
    )

    rows = []
    for index, entry in enumerate(history):
        prior = history[index + 1] if index + 1 < len(history) else None
        if prior is not None and prior.tax_year != entry.tax_year - 1:
            prior = None
        cap_status = evaluate_cap_status(entry, prior, has_typed_cap_flag=has_typed_cap_flag)
        rows.append(
            {
                "tax_year": entry.tax_year,
                "assessed_value": entry.assessed_value,
                "appraised_value": entry.appraised_value,
                "market_value": entry.market_value,
                "increase_percent": year_over_year_percent(
                    entry.assessed_value, prior.assessed_value if prior else None
                ),
                "capped_value": getattr(entry, capped_value_field) if capped_value_field else None,
                "capped_increase_percent": _capped_increase_percent(
                    entry, prior, capped_value_field, cap_status
                ),
                "cap_reported": reports_cap(entry),
                "cap_status": cap_status,
            }
        )
    return rows


__all__ = [
    "TaxImpactResult",
    "evaluate_assessment_history",
    "history_availability_notice",
    "history_difference_notice",
    "year_over_year_percent",
]
