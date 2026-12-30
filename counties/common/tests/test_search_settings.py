"""The search settings of the comparables page keep the value that the page searched with (#606)."""

from __future__ import annotations

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse

from counties.common.tests.test_shared_route_characterization import COUNTIES

SETTINGS = ("max_distance", "min_score", "max_results")
PRESETS = {
    "max_distance": {str(n): f"{n} miles" for n in (5, 10, 15, 20, 25)},
    "min_score": {str(n): f"{n}+" for n in (10, 20, 30, 40, 50, 60, 70)},
    "max_results": {str(n): f"{n} results" for n in (20, 50, 100)},
}
DEFAULTS = {"max_distance": "10", "min_score": "30", "max_results": "20"}


class SearchSettingTests(TestCase):
    def setUp(self):
        for county in COUNTIES:
            county.make_subject()

    def each_county(self):
        for county in COUNTIES:
            with self.subTest(county=county.slug):
                yield reverse(
                    county.adapter.profile.url_name("similar_properties"), args=[county.key]
                )

    def form(self, url: str, params: dict[str, str]) -> tuple[dict, dict]:
        """Every option of each setting, and the selected ones, as value and label."""
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        options, selected = {}, {}
        for name in SETTINGS:
            found = page.select(f'select[name="{name}"] option')
            options[name] = {option["value"]: option.text for option in found}
            self.assertEqual(len(found), len(options[name]), "an option is there twice")
            selected[name] = [option["value"] for option in found if option.has_attr("selected")]
        return options, selected

    def test_another_value_is_one_more_selected_option(self):
        cases = [
            ("max_distance", "50", "50", "50 miles"),
            ("max_distance", "999", "50", "50 miles"),
            ("max_distance", "0", "0.1", "0.1 miles"),
            ("max_distance", "1", "1", "1 mile"),
            ("min_score", "37.5", "37.5", "37.5+"),
            ("min_score", "37.55", "37.55", "37.55+"),
            ("min_score", "-4", "0", "0+"),
            ("min_score", "150", "100", "100+"),
            ("max_results", "37", "37", "37 results"),
            ("max_results", "0", "1", "1 result"),
        ]
        for url in self.each_county():
            for name, sent, value, label in cases:
                with self.subTest(name, sent=sent):
                    options, selected = self.form(url, {name: sent})
                    self.assertEqual(options, PRESETS | {name: PRESETS[name] | {value: label}})
                    self.assertEqual(
                        selected, {n: [v] for n, v in (DEFAULTS | {name: value}).items()}
                    )
                    numbers = [float(option) for option in options[name]]
                    self.assertEqual(numbers, sorted(numbers))

    def test_a_preset_or_no_value_gives_only_the_presets(self):
        cases = [(name, value, value) for name in SETTINGS for value in PRESETS[name]]
        cases += [("max_results", "500", "100")]
        cases += [
            ("max_results", sent, DEFAULTS["max_results"]) for sent in ("37.5", "abc", "nan", "")
        ]
        for url in self.each_county():
            for name, sent, value in cases:
                with self.subTest(name, sent=sent):
                    options, selected = self.form(url, {name: sent} if sent else {})
                    self.assertEqual(options, PRESETS)
                    self.assertEqual(
                        selected, {n: [v] for n, v in (DEFAULTS | {name: value}).items()}
                    )

    def test_sending_the_form_searches_with_the_same_numbers(self):
        sent = {"max_distance": "12.345678", "min_score": "37.55", "max_results": "37"}
        for url in self.each_county():
            _, selected = self.form(url, sent)
            again = self.client.get(url, {name: values[0] for name, values in selected.items()})
            self.assertEqual(
                {name: again.context[name] for name in SETTINGS},
                {"max_distance": 12.345678, "min_score": 37.55, "max_results": 37},
            )
