"""Pure-data SVG layout for the two charts every county's report shows.

These return plain dicts of coordinates; the templates draw the SVG. Nothing
here touches a model, which is why both counties can share one copy.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from counties.common.contracts import ScoreComponent


def score_breakdown_summary(components: Sequence[ScoreComponent]) -> str:
    """One-line ``"Living area: 20.4/24; Bedrooms: 14.0/14"`` for CSV columns."""
    parts = []
    for component in components:
        if component.points is None:
            continue
        parts.append(f"{component.label}: {component.points}/{component.weight}")
    return "; ".join(parts)


def assessment_history_chart(rows: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Line chart of assessed value over time, oldest year on the left."""
    values = [
        (int(row["tax_year"]), float(row["assessed_value"]))
        for row in rows
        if row.get("assessed_value") is not None
    ]
    if not values:
        return None

    values.sort(key=lambda item: item[0])
    width = 520.0
    height = 180.0
    # Clears an eight-digit dollar label, which the template draws from x = 4 at
    # font size 11, with room for the first year's dot.
    left = 80.0
    right = 16.0
    top = 16.0
    bottom = 28.0
    plot_width = width - left - right
    plot_height = height - top - bottom

    amounts = [amount for _, amount in values]
    min_amount = min(amounts)
    max_amount = max(amounts)
    amount_span = max_amount - min_amount
    year_span = max(len(values) - 1, 1)

    def y_for(amount: float) -> float:
        # An unchanged value has no range to scale by; its line sits halfway up.
        drop = (max_amount - amount) / amount_span if amount_span else 0.5
        return round(top + (plot_height * drop), 2)

    points = []
    for index, (year, amount) in enumerate(values):
        x = left + (plot_width * index / year_span)
        points.append({"year": year, "amount": amount, "x": round(x, 2), "y": y_for(amount)})

    if len(points) == 1:
        path = f"M {points[0]['x']} {points[0]['y']}"
    else:
        path = "M " + " L ".join(f"{point['x']} {point['y']}" for point in points)

    tick_amounts = [max_amount]
    if amount_span:
        tick_amounts += [max_amount - (amount_span / 2), min_amount]
    y_ticks = [{"amount": amount, "y": y_for(amount)} for amount in tick_amounts]

    return {
        "width": round(width),
        "height": round(height),
        "path": path,
        "points": points,
        "y_ticks": y_ticks,
        "baseline_y": round(top + plot_height, 2),
        "left": round(left, 2),
        "right": round(width - right, 2),
    }


def _to_the_cent(value: float) -> Decimal:
    """``value`` as the templates' ``floatformat:2`` prints it, which rounds half a cent up."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _price_range_labels(bars: Sequence[dict[str, Any]]) -> list[str]:
    """``"$120-$121"`` for each bar, in cents when whole dollars would repeat a price range."""
    ends = [(f"{bar['low']:.0f}", f"{bar['high']:.0f}") for bar in bars]
    if len(set(ends)) < len(ends) or any(low == high for low, high in ends):
        ends = [(f"{bar['low']:.2f}", f"{bar['high']:.2f}") for bar in bars]
    return [f"${low}-${high}" for low, high in ends]


def _side_of_range(value: float | None, low: float, high: float) -> str | None:
    """``"above"`` or ``"below"`` when ``value`` prints as a price outside ``low`` to ``high``."""
    if value is None:
        return None
    price = _to_the_cent(value)
    if price > _to_the_cent(high):
        return "above"
    if price < _to_the_cent(low):
        return "below"
    return None


#: The widest the $/sqft chart's "Your Home" and "Avg" labels are drawn at font size 11,
#: across the font stacks measured in Chromium for issue #315.
SUBJECT_LABEL_WIDTH = 61
AVERAGE_LABEL_WIDTH = 21


def ppsf_distribution_chart(
    comp_values: Sequence[float], subject_value: float | None, bins: int = 10
) -> dict[str, Any] | None:
    """Histogram of comparable $/sqft with average and subject markers.

    Comparables that all print as the same price have no range to draw, so they
    get ``no_spread`` with their count and price in place of a layout.

    ``subject_side`` is ``"above"`` or ``"below"`` when the subject is priced outside
    the comparables' range. The axis stays on the comparables, so the subject's
    marker sits at that edge.

    ``subject_label_x`` is where a subject inside the range has its label centred: on its
    marker, or as near as keeps the label inside the chart. A subject label that would run
    into the average's has the top row to itself, and ``average_drop`` moves the average's
    label to the row below.
    """
    if not comp_values:
        return None

    values = sorted(comp_values)
    min_value = values[0]
    max_value = values[-1]
    subject_side = _side_of_range(subject_value, min_value, max_value)
    if _to_the_cent(min_value) == _to_the_cent(max_value):
        return {
            "no_spread": True,
            "comparable_count": len(values),
            "value": min_value,
            "subject_side": subject_side,
        }

    bin_count = max(4, min(12, bins))
    bin_size = (max_value - min_value) / bin_count
    counts = [0] * bin_count
    for value in values:
        index = int((value - min_value) / bin_size)
        counts[min(index, bin_count - 1)] += 1

    max_count = max(counts) if counts else 1
    bar_width = 32
    bar_gap = 6
    chart_height = 170
    width = (bin_count * bar_width) + ((bin_count - 1) * bar_gap)
    span = max_value - min_value

    average_value = statistics.mean(values)
    average_x = round(max(0.0, min(1.0, (average_value - min_value) / span)) * width, 2)

    subject_x = None
    subject_label_x = None
    labels_overlap = False
    if subject_value is not None:
        subject_x = round(max(0.0, min(1.0, (subject_value - min_value) / span)) * width, 2)
        half_label = SUBJECT_LABEL_WIDTH / 2
        subject_label_x = max(half_label, min(width - half_label, subject_x))
        labels_overlap = (
            abs(subject_label_x - average_x) < (SUBJECT_LABEL_WIDTH + AVERAGE_LABEL_WIDTH) / 2
        )

    # The label of a subject outside the range is always long enough to run into the
    # average's, so the average drops to a row of its own below it.
    average_drop = 14 if subject_side or labels_overlap else 0
    # Below a label on the first row, whose baseline the template puts at 12.
    subject_line_top = 18
    if subject_x is not None and abs(subject_x - average_x) < AVERAGE_LABEL_WIDTH / 2:
        # The line would run through the average's label on its way down.
        subject_line_top += average_drop
    chart_top = 20 + average_drop
    chart_bottom = 34
    axis_y = chart_top + chart_height

    bars: list[dict[str, Any]] = []
    for idx, count in enumerate(counts):
        height = (count / max_count) * chart_height if max_count else 0
        low = min_value + (idx * bin_size)
        bars.append(
            {
                "x": round(idx * (bar_width + bar_gap), 2),
                "y": round(axis_y - height, 2),
                "width": bar_width,
                "height": round(height, 2),
                "count": count,
                "low": round(low, 2),
                "high": round(low + bin_size, 2),
            }
        )

    tick_bars = [bars[idx] for idx in sorted({0, max(0, bin_count // 2), bin_count - 1})]
    x_ticks = [
        {"x": round(float(bar["x"]) + (bar_width / 2), 2), "label": label}
        for bar, label in zip(tick_bars, _price_range_labels(tick_bars), strict=True)
    ]

    return {
        "no_spread": False,
        "bars": bars,
        "width": width,
        "height": chart_top + chart_height + chart_bottom,
        "axis_y": axis_y,
        "min_value": round(min_value, 2),
        "max_value": round(max_value, 2),
        "average_value": round(average_value, 2),
        "average_x": average_x,
        "average_drop": average_drop,
        "max_count": max_count,
        "subject_x": subject_x,
        "subject_label_x": subject_label_x,
        "subject_line_top": subject_line_top,
        "subject_side": subject_side,
        "x_ticks": x_ticks,
    }
