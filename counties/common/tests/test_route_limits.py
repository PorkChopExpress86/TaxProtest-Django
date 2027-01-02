"""Every shared county page is under a request limit, and the health checks are not (#745)."""

from __future__ import annotations

from unittest.mock import patch

import time_machine
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from counties.brazoria.adapter import adapter as brazoria_adapter
from counties.brazos.adapter import adapter as brazos_adapter
from counties.common.contracts import CountyAdapter
from counties.harris.adapter import adapter as harris_adapter

ADAPTERS = (harris_adapter, brazos_adapter, brazoria_adapter)
REPORT_PAGES = (
    "similar_properties",
    "protest_analysis",
    "protest_analysis_export",
    "protest_analysis_pdf",
)
OFF = {"search": 0, "report": 0, "export": 0}


@time_machine.travel("2026-06-15 12:00:10+00:00", tick=False)
class RouteLimitTests(TestCase):
    def status(self, adapter: CountyAdapter, page: str, address: str = "203.0.113.7") -> int:
        args = ["KEY123"] if page in REPORT_PAGES else []
        url = reverse(adapter.profile.url_name(page), args=args)
        return self.client.get(url, REMOTE_ADDR=address).status_code

    def test_every_page_of_every_county_is_refused_above_its_limit(self):
        for kind, pages in (
            ("search", ["index"]),
            ("report", REPORT_PAGES),
            ("export", ["export_csv"]),
        ):
            for page in pages:
                for number, adapter in enumerate(ADAPTERS):
                    address = f"203.0.113.{number}"
                    with (
                        self.subTest(page=page, county=adapter.profile.slug),
                        # A page that counted for another kind would never be refused here.
                        override_settings(REQUESTS_PER_MINUTE=OFF | {kind: 1}),
                    ):
                        cache.clear()
                        self.assertNotEqual(self.status(adapter, page, address), 429)
                        with self.assertNumQueries(0):
                            self.assertEqual(self.status(adapter, page, address), 429)

    @override_settings(REQUESTS_PER_MINUTE=OFF | {"report": 4})
    def test_the_pages_of_one_kind_share_one_limit_in_all_counties(self):
        answers = [
            self.status(harris_adapter, "similar_properties"),
            self.status(harris_adapter, "protest_analysis"),
            self.status(harris_adapter, "protest_analysis_pdf"),
            self.status(brazos_adapter, "protest_analysis"),
            self.status(brazoria_adapter, "similar_properties"),
        ]

        self.assertEqual(answers, [404, 404, 404, 404, 429])

    @override_settings(REQUESTS_PER_MINUTE=OFF | {"search": 1, "report": 1, "export": 1})
    def test_the_health_checks_are_never_refused(self):
        with patch("taxprotest.views.redis"):
            for name in ("healthz", "readiness", "about"):
                with self.subTest(name=name):
                    answers = [self.client.get(reverse(name)).status_code for _ in range(5)]
                    self.assertEqual(answers, [200] * 5)
