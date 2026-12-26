"""``show_import_sources`` names the folders that a real Brazos import starts from.

An older zip lies in the download folder. After each import that downloads a newer one, the command
runs, and then an enrichment without a download, which loads the files it starts from.
"""

from __future__ import annotations

import re
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection

from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_bcad_archives import (
    CAD_LINK,
    GIS_LINK,
    JULY,
    NESTED_SEPTEMBER,
    NEWER_LONGITUDE,
    NEWER_PARCELS,
    NEWER_VALUE,
    OLDER_LONGITUDE,
    OLDER_PARCELS,
    OLDER_VALUE,
    YEAR,
    EnrichmentTestCase,
    certified_archive_name,
)
from counties.common.models import ImportOperation


class ShowBrazosImportSourcesTests(EnrichmentTestCase):
    def show(self) -> str:
        output = StringIO()
        call_command("show_import_sources", county="brazos", stdout=output)
        return output.getvalue()

    def assert_an_import_starts_where_the_command_says(
        self, expected: ImportOperation | None
    ) -> None:
        output = self.show()
        named = re.findall(r"The next import starts from the folder of import (\S+):", output)
        self.assertEqual(named, [str(expected.pk)] * 2 if expected else [], output)
        themselves = re.findall(r"The next import starts from the .* itself", output)
        self.assertEqual(len(themselves), 0 if expected else 2, output)

        operation = self.apply()

        reused = {
            str(root): str(expected.pk) for root in (self.downloads, self.extracted) if expected
        }
        self.assertEqual(operation.evidence.get("reused_from", {}), reused)

    def stage_an_older_gis_zip(self) -> bytes:
        """Put the older zip in the download folder, and return a newer one."""
        self.stage_gis(NEWER_PARCELS, newer=True)
        newer = self.gis_archive.read_bytes()
        self.stage_gis(OLDER_PARCELS)
        return newer

    def test_before_any_import(self):
        self.stage_an_older_gis_zip()

        self.assert_an_import_starts_where_the_command_says(None)

    def test_an_enrichment_rejected_by_its_threshold(self):
        """It ended ``failed``, but its download is used. Any other failed one is not."""
        newer = self.stage_an_older_gis_zip()
        PropertyAccount.objects.create(prop_id="000000099999", tax_year=self.TARGET)
        for error, expected, longitude in (
            ("below the required threshold", True, NEWER_LONGITUDE),
            ("disk", False, OLDER_LONGITUDE),
        ):
            with self.subTest(error):
                ImportOperation.objects.all().delete()
                with (
                    self.portal(GIS_LINK, newer),
                    self.assertRaisesMessage((CommandError, OSError), error),
                    patch(
                        "counties.brazos.coordinate_enrichment.record_sources",
                        side_effect=None if expected else OSError("disk"),
                    ),
                ):
                    self.apply("--minimum-match-rate", "0.9", "--force", download=True)
                enrichment = self.latest_enrichment()
                self.assertEqual(enrichment.status, "failed")

                self.assert_an_import_starts_where_the_command_says(
                    enrichment if expected else None
                )

                self.assertEqual(self.longitude(self.TARGET), longitude)

    def test_an_import_of_which_only_the_publication_failed(self):
        self.stage_an_older_gis_zip()
        self.stage_cad(NESTED_SEPTEMBER, assessed=NEWER_VALUE)
        newer = (self.downloads / certified_archive_name(YEAR)).read_bytes()
        self.stage_cad(JULY, assessed=OLDER_VALUE)
        self.publish("load_brazos_cad")

        def fail(execute, sql, params, many, context):
            if sql.startswith("ALTER TABLE") and "SET SCHEMA public" in sql:
                raise OSError("Publication connection interrupted")
            return execute(sql, params, many, context)

        for state in ("prepared", "published"):
            with self.subTest(state):
                with (
                    self.portal(CAD_LINK, newer),
                    connection.execute_wrapper(fail),
                    self.assertRaisesMessage(OSError, "Publication connection interrupted"),
                ):
                    self.run_command(
                        "load_brazos_cad", "--year", str(YEAR), "--force", download=True
                    )
                failed = ImportOperation.objects.latest("started_at")
                if state == "published":
                    self._apply_as_reviewer(failed)
                self.activate_target()
                self.assertEqual((failed.status, failed.candidate.state), ("failed", state))
                self.assertIn(f"; candidate {failed.candidate.pk} {state}", self.show())

                self.assert_an_import_starts_where_the_command_says(failed)

                self.publish("load_brazos_cad")

    def _apply_as_reviewer(self, operation: ImportOperation) -> None:
        user, _ = get_user_model().objects.get_or_create(
            username="reviewer", defaults={"is_staff": True, "is_superuser": True}
        )
        self.client.force_login(user)
        self._apply(operation.candidate)
        operation.candidate.refresh_from_db()
