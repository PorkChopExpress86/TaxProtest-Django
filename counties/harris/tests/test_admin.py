from __future__ import annotations

from typing import cast
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission, UserManager
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse


class AdminETLPipelineViewTests(TestCase):
    def setUp(self) -> None:
        user_model = get_user_model()
        user_manager = cast(UserManager, user_model.objects)
        self.superuser = user_manager.create_superuser(
            username="admin",
            email="admin@example.com",
            password="password123",
        )
        self.regular_user = user_manager.create_user(
            username="regular",
            email="regular@example.com",
            password="password123",
        )
        self.changelist_url = reverse("admin:data_downloadrecord_changelist")
        self.etl_url = reverse("admin:data_downloadrecord_etl_pipeline")

    def test_etl_pipeline_page_requires_admin_access(self) -> None:
        response = self.client.get(self.etl_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_non_staff_user_cannot_access_etl_pipeline_page(self) -> None:
        self.client.force_login(self.regular_user)

        response = self.client.get(self.etl_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_admin_changelist_shows_etl_pipeline_link(self) -> None:
        self.client.force_login(self.superuser)

        response = self.client.get(self.changelist_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("admin:data_downloadrecord_etl_pipeline"))
        self.assertContains(response, "Re-download &amp; run ETL pipeline")

    def test_superuser_can_view_etl_pipeline_page(self) -> None:
        self.client.force_login(self.superuser)

        response = self.client.get(self.etl_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Queue ETL pipeline")
        self.assertContains(response, "HCAD data year")

    @patch("counties.harris.admin.run_etl_pipeline.delay")
    def test_superuser_can_queue_etl_pipeline(self, mocked_delay) -> None:
        self.client.force_login(self.superuser)
        mocked_delay.return_value.id = "etl-task-123"

        response = self.client.post(self.etl_url, {"data_year": 2026}, follow=True)

        mocked_delay.assert_called_once_with(
            skip_download=False,
            skip_extract=False,
            skip_load=False,
            prepare_only=False,
            data_year=2026,
            actor="admin",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["PATH_INFO"], self.changelist_url)

        queued_messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("etl-task-123" in message for message in queued_messages))
        self.assertTrue(any("prepare_only=False" in message for message in queued_messages))

    def test_etl_pipeline_page_offers_prepare_only_and_says_that_a_run_publishes(self) -> None:
        self.client.force_login(self.superuser)

        response = self.client.get(self.etl_url)

        self.assertContains(response, 'type="checkbox" name="prepare_only"')
        self.assertFalse(response.context["form"]["prepare_only"].value())
        self.assertContains(
            response,
            "Stop at a prepared candidate. Review and apply it under Import candidates.",
        )
        self.assertContains(response, "published at once when its candidate qualifies")

    @patch("counties.harris.admin.run_etl_pipeline.delay")
    def test_superuser_can_queue_a_prepare_only_run(self, mocked_delay) -> None:
        self.client.force_login(self.superuser)
        mocked_delay.return_value.id = "etl-task-123"

        response = self.client.post(
            self.etl_url, {"data_year": 2026, "prepare_only": "on"}, follow=True
        )

        self.assertIs(mocked_delay.call_args.kwargs["prepare_only"], True)
        queued_messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("prepare_only=True" in message for message in queued_messages))

    @patch("counties.harris.admin.run_etl_pipeline.delay")
    def test_prepare_only_with_skip_load_shows_an_error_and_queues_nothing(
        self, mocked_delay
    ) -> None:
        self.client.force_login(self.superuser)

        response = self.client.post(self.etl_url, {"prepare_only": "on", "skip_load": "on"})

        self.assertContains(
            response, "Prepare only cannot be combined with Skip load, which prepares no candidate."
        )
        mocked_delay.assert_not_called()

    def test_staff_without_downloadrecord_permission_is_forbidden_from_etl_views(self) -> None:
        user_manager = cast(UserManager, get_user_model().objects)
        staff_user = user_manager.create_user(
            username="staff_no_perm",
            email="staff@example.com",
            password="password123",
            is_staff=True,
        )
        self.client.force_login(staff_user)

        for url in (
            self.etl_url,
            reverse("admin:data_downloadrecord_trigger_gis_import"),
            reverse("admin:data_downloadrecord_trigger_building_import"),
            reverse("admin:data_downloadrecord_task_status", args=["task-1"]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url).status_code, 403)

    @patch("counties.harris.admin.download_and_import_gis_data.delay")
    def test_staff_with_change_downloadrecord_permission_can_access_etl_views(
        self, mocked_delay
    ) -> None:
        user_manager = cast(UserManager, get_user_model().objects)
        staff_user = user_manager.create_user(
            username="staff_with_perm",
            email="perm@example.com",
            password="password123",
            is_staff=True,
        )
        perm = Permission.objects.get(
            content_type__app_label="data", codename="change_downloadrecord"
        )
        staff_user.user_permissions.add(perm)
        self.client.force_login(staff_user)
        mocked_delay.return_value.id = "gis-task-1"

        self.assertEqual(self.client.get(self.etl_url).status_code, 200)
        response = self.client.post(reverse("admin:data_downloadrecord_trigger_gis_import"))
        self.assertEqual(response.status_code, 302)
        mocked_delay.assert_called_once_with(actor="staff_with_perm")
