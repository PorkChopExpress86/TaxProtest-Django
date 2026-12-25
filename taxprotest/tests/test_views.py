"""Site-wide views: the pages that belong to no single county."""

from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse


class AboutPageTests(TestCase):
    def test_about_renders(self):
        response = self.client.get(reverse("about"))
        self.assertEqual(response.status_code, 200)

    def test_about_names_the_hcad_files_the_site_loads(self):
        response = self.client.get(reverse("about"))

        page = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(
            [code.text for code in page.find_all("code")],
            [
                "Real_acct_owner.zip",
                "Real_building_land.zip",
                "Real_jur_exempt.zip",
                "Hearing_files.zip",
                "Parcels.zip",
            ],
        )

    def test_about_shows_and_links_to_hcads_download_address(self):
        response = self.client.get(reverse("about"))

        page = BeautifulSoup(response.content, "html.parser")
        (link,) = page.select('main a[href*="hcad.org"]')
        self.assertEqual(link["href"], "https://download.hcad.org/data/")
        self.assertEqual(link.text.strip(), "https://download.hcad.org/data/")

    def test_about_score_table_scrolls_sideways_in_its_box(self):
        response = self.client.get(reverse("about"))

        page = BeautifulSoup(response.content, "html.parser")
        (table,) = page.select("main table")
        self.assertIn("overflow-x-auto", table.parent["class"])
        self.assertNotIn("overflow-hidden", table.parent["class"])


class HealthEndpointsTests(TestCase):
    def test_healthz_ok(self):
        response = self.client.get(reverse("healthz"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    @patch("taxprotest.views.redis")
    def test_readiness_ok_with_redis(self, mock_redis):
        client = MagicMock()
        mock_redis.from_url.return_value = client

        response = self.client.get(reverse("readiness"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["redis"], "ok")
        mock_redis.from_url.assert_called_once()
        client.ping.assert_called_once()
        client.close.assert_called_once()

    @patch("taxprotest.views.redis")
    def test_readiness_handles_redis_error_without_leaking_exception(self, mock_redis):
        mock_redis.from_url.side_effect = ConnectionError("secret-redis-host")

        response = self.client.get(reverse("readiness"))

        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data["redis"], "error")
        self.assertEqual(data["detail_redis"], "unavailable")
        self.assertNotIn("secret-redis-host", response.content.decode())

    @patch("taxprotest.views.redis")
    def test_readiness_closes_redis_client_when_ping_raises(self, mock_redis):
        client = MagicMock()
        client.ping.side_effect = ConnectionError("ping-boom")
        mock_redis.from_url.return_value = client

        response = self.client.get(reverse("readiness"))

        self.assertEqual(response.status_code, 503)
        client.close.assert_called_once()
        self.assertNotIn("ping-boom", response.content.decode())

    @patch("taxprotest.views.connection.cursor", side_effect=RuntimeError("db-secret-dsn"))
    def test_healthz_does_not_leak_database_exception(self, _mock_cursor):
        response = self.client.get(reverse("healthz"))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "error", "detail": "unavailable"})
