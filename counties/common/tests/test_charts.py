"""counties/common/charts.py: pure SVG/summary layout helpers."""

from __future__ import annotations

from django.test import SimpleTestCase

from counties.common.charts import (
    assessment_history_chart,
    ppsf_distribution_chart,
    score_breakdown_summary,
)
from counties.common.contracts import ScoreComponent


class ScoreBreakdownSummaryTests(SimpleTestCase):
    def test_formats_each_scored_component(self):
        components = [
            ScoreComponent(
                name="living_area", label="Living Area", weight=24.0, similarity=0.9, points=21.6
            ),
            ScoreComponent(
                name="bedrooms", label="Bedrooms", weight=14.0, similarity=1.0, points=14.0
            ),
        ]

        summary = score_breakdown_summary(components)

        self.assertEqual(summary, "Living Area: 21.6/24.0; Bedrooms: 14.0/14.0")

    def test_skips_components_with_no_points(self):
        # A factor neither property had data for -- points is None, not 0.
        components = [
            ScoreComponent(
                name="living_area", label="Living Area", weight=24.0, similarity=0.9, points=21.6
            ),
            ScoreComponent(
                name="stories", label="Stories", weight=4.0, similarity=None, points=None
            ),
        ]

        summary = score_breakdown_summary(components)

        self.assertEqual(summary, "Living Area: 21.6/24.0")
        self.assertNotIn("Stories", summary)

    def test_empty_list_gives_an_empty_string(self):
        self.assertEqual(score_breakdown_summary([]), "")


def _history(*amounts, first_year=2023):
    return [
        {"tax_year": first_year + offset, "assessed_value": amount}
        for offset, amount in enumerate(amounts)
    ]


class AssessmentHistoryChartTests(SimpleTestCase):
    # Where each dollar label ended when drawn from x = 4 at font size 11, as
    # measured in Chromium for issue #274, and the radius the template gives a dot.
    LABEL_END_X = {280_000: 51.7, 1_250_000: 60.2, 12_500_000: 66.5}
    DOT_RADIUS = 4

    def test_plot_starts_to_the_right_of_every_dollar_label(self):
        for amount, label_end_x in self.LABEL_END_X.items():
            with self.subTest(amount=amount):
                chart = assessment_history_chart(_history(amount, amount * 1.1, amount * 1.2))

                self.assertGreater(chart["left"], label_end_x)
                first_dot_edge = min(point["x"] for point in chart["points"]) - self.DOT_RADIUS
                self.assertGreater(first_dot_edge, label_end_x)

    def test_unchanged_value_gives_one_tick_that_every_dot_sits_on(self):
        for years, amounts in (("three years", [350_000] * 3), ("one year", [350_000])):
            with self.subTest(years):
                chart = assessment_history_chart(_history(*amounts))

                self.assertEqual([tick["amount"] for tick in chart["y_ticks"]], [350_000])
                self.assertEqual(len(chart["points"]), len(amounts))
                for point in chart["points"]:
                    self.assertEqual(point["y"], chart["y_ticks"][0]["y"])

    def test_changing_value_gives_ticks_at_the_highest_middle_and_lowest_amounts(self):
        chart = assessment_history_chart(_history(280_000, 300_000, 360_000, 320_000))

        top, middle, bottom = chart["y_ticks"]
        self.assertEqual(
            [top["amount"], middle["amount"], bottom["amount"]], [360_000, 320_000, 280_000]
        )
        self.assertLess(top["y"], middle["y"])
        self.assertLess(middle["y"], bottom["y"])
        self.assertAlmostEqual(middle["y"] - top["y"], bottom["y"] - middle["y"], places=1)

        lowest, quarter, highest, half = (point["y"] for point in chart["points"])
        self.assertEqual([lowest, half, highest], [bottom["y"], middle["y"], top["y"]])
        # $300,000 is a quarter of the way up from $280,000 to $360,000.
        self.assertAlmostEqual(quarter, (middle["y"] + bottom["y"]) / 2, places=1)

    def test_no_assessed_values_gives_no_chart(self):
        self.assertIsNone(assessment_history_chart([]))
        self.assertIsNone(assessment_history_chart(_history(None, None)))


class PpsfDistributionChartTests(SimpleTestCase):
    def _axis_labels(self, *comp_values):
        chart = ppsf_distribution_chart(comp_values, 125.0)
        return [tick["label"] for tick in chart["x_ticks"]]

    def test_axis_labels_show_cents_when_whole_dollars_would_repeat(self):
        self.assertEqual(
            self._axis_labels(125.0, 125.5, 126.0),
            ["$125.00-$125.10", "$125.50-$125.60", "$125.90-$126.00"],
        )

    def test_axis_labels_stay_in_whole_dollars_when_those_differ(self):
        self.assertEqual(
            self._axis_labels(120.0, 124.0, 130.0), ["$120-$121", "$125-$126", "$129-$130"]
        )

    def test_values_that_match_to_the_cent_have_no_spread(self):
        # 125.005 and 125.0149 both print as $125.01.
        chart = ppsf_distribution_chart([125.005, 125.0149, 125.01], 175.0)

        self.assertTrue(chart["no_spread"])
        self.assertEqual(chart["comparable_count"], 3)
        self.assertNotIn("bars", chart)

    def test_values_a_cent_apart_have_a_spread(self):
        # Closer together than the pair above, but printed as $125.00 and $125.01.
        chart = ppsf_distribution_chart([125.0049, 125.005], 175.0)

        self.assertFalse(chart["no_spread"])
        self.assertEqual(sum(bar["count"] for bar in chart["bars"]), 2)

    def test_no_comparables_gives_no_chart(self):
        self.assertIsNone(ppsf_distribution_chart([], 125.0))

    def test_reports_which_side_of_the_comparables_the_home_is_on(self):
        # The highest prints as $130.00 and the lowest as $120.00.
        spread = [120.004, 124.0, 129.996]
        no_spread = [125.005, 125.0149]
        sides = (
            (spread, 175.0, "above"),
            (spread, 130.005, "above"),
            (spread, 130.0049, None),
            (spread, 130.0, None),
            (spread, 125.0, None),
            (spread, 120.0, None),
            (spread, 119.995, None),
            (spread, 119.9949, "below"),
            (spread, 90.0, "below"),
            (spread, None, None),
            (no_spread, 175.0, "above"),
            (no_spread, 125.0149, None),
            (no_spread, 125.005, None),
            (no_spread, 90.0, "below"),
            (no_spread, None, None),
        )
        for comp_values, home, side in sides:
            with self.subTest(comparables=comp_values, home=home):
                chart = ppsf_distribution_chart(comp_values, home)

                self.assertEqual(chart["subject_side"], side)


class HomeLabelPlacementTests(SimpleTestCase):
    """Where the "Your Home" label sits for a home inside the comparables' range, and where the
    home's line starts."""

    # The widest each label was drawn at font size 11, centred on its x, across seven font
    # stacks measured in Chromium for issue #315.
    HOME_LABEL = 60.7
    AVERAGE_LABEL = 20.4
    #: The tallest glyph box, so two labels this far apart vertically do not touch.
    ROW = 11

    #: One average near the middle of the range, one near its low end, and one that only the
    #: label of a home at the low end reaches, once it is held inside the chart.
    COMPARABLES = ((120, 124, 130), (*[120] * 9, 130), (*[120] * 6, 130))

    def _homes(self):
        """A chart for homes a dime apart across each range, with both ends of it."""
        for comp_values in self.COMPARABLES:
            for dimes in range(1200, 1301):
                yield comp_values, dimes / 10, ppsf_distribution_chart(comp_values, dimes / 10)

    def _would_overlap(self, chart):
        gap = abs(chart["subject_label_x"] - chart["average_x"])
        return gap < (self.HOME_LABEL + self.AVERAGE_LABEL) / 2

    def test_the_label_stays_inside_the_chart(self):
        for comp_values, home, chart in self._homes():
            with self.subTest(comparables=comp_values, home=home):
                self.assertGreaterEqual(chart["subject_label_x"] - self.HOME_LABEL / 2, 0)
                self.assertLessEqual(chart["subject_label_x"] + self.HOME_LABEL / 2, chart["width"])

    def test_labels_that_would_overlap_are_on_separate_rows(self):
        overlapping = 0
        for comp_values, home, chart in self._homes():
            if self._would_overlap(chart):
                overlapping += 1
                with self.subTest(comparables=comp_values, home=home):
                    self.assertGreaterEqual(chart["average_drop"], self.ROW)
        self.assertGreater(overlapping, 20)

    def test_the_homes_line_starts_below_an_average_label_it_would_cross(self):
        # The home's label is on the first row and the average's on the second.
        crossing = ppsf_distribution_chart([120, 124, 130], 124.7)
        beside = ppsf_distribution_chart([120, 124, 130], 125.5)

        average_baseline = crossing["average_drop"] + 12
        self.assertGreater(crossing["subject_line_top"], average_baseline)
        self.assertEqual(beside["average_drop"], crossing["average_drop"])
        self.assertLess(beside["subject_line_top"], average_baseline)

    def test_a_line_at_an_edge_also_starts_below_an_average_label_it_would_cross(self):
        # With 49 of 50 comparables at one price, the average is within half its label of that edge.
        for comp_values, home in (([120] + [130] * 49, 135), ([130] + [120] * 49, 115)):
            with self.subTest(home=home):
                crossing = ppsf_distribution_chart(comp_values, home)
                beside = ppsf_distribution_chart([120, 124, 130], home)

                average_baseline = crossing["average_drop"] + 12
                self.assertGreaterEqual(crossing["subject_line_top"], average_baseline + 4)
                self.assertEqual(beside["average_drop"], crossing["average_drop"])
                self.assertLess(beside["subject_line_top"], average_baseline)

    def test_a_second_row_moves_the_bars_and_the_axis_down_by_14(self):
        for home, bar_top, axis_y, height in ((121, 20, 190, 224), (125, 34, 204, 238)):
            with self.subTest(home=home):
                chart = ppsf_distribution_chart([120, 124, 130], home)

                self.assertEqual(min(bar["y"] for bar in chart["bars"]), bar_top)
                self.assertEqual(chart["axis_y"], axis_y)
                self.assertEqual(chart["height"], height)

    def test_a_home_clear_of_the_average_and_the_edges_keeps_one_row(self):
        # The average, $124.67, is at x = 174.53.
        for home, x in ((121.0, 37.4), (123.5, 130.9), (126.0, 224.4), (129.0, 336.6)):
            with self.subTest(home=home):
                chart = ppsf_distribution_chart([120, 124, 130], home)

                self.assertEqual(chart["subject_x"], x)
                self.assertEqual(chart["subject_label_x"], x)
                self.assertEqual(chart["average_drop"], 0)
                self.assertEqual(chart["subject_line_top"], 18)
                self.assertEqual(chart["height"], 224)
