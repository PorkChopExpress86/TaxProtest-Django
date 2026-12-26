"""What a Brazos import makes of a source file whose name is not valid UTF-8 (#423)."""

from __future__ import annotations

import os

from django.core.management import CommandError

from counties.brazos.models import PropertyAccount
from counties.brazos.tests.test_bcad_archives import JULY, YEAR, BcadArchiveTestCase
from counties.common.models import ImportOperation

VALUE = 230000


class UndecodableNameTests(BcadArchiveTestCase):
    def test_the_import_fails_with_the_name_and_the_next_one_publishes(self):
        self.stage_cad(JULY, assessed=VALUE)
        for folder in (self.downloads, self.extracted):
            with self.subTest(folder.name):
                placed = folder / os.fsdecode(b"caf\xe9.zip")
                placed.write_bytes(b"by hand")
                published = list(PropertyAccount.objects.order_by("pk").values())
                message = (
                    rf"The name of {folder}/caf\xe9.zip is not valid UTF-8. "
                    "Rename or remove the file, then import again."
                )

                with self.assertRaises((CommandError, RuntimeError)) as raised:
                    self.run_command("load_brazos_cad", "--year", str(YEAR))

                self.assertIn(message, str(raised.exception))
                failed = ImportOperation.objects.latest("started_at")
                self.assertEqual((failed.status, failed.errors), ("failed", [message]))
                self.assertIsNotNone(failed.finished_at)
                self.assertEqual(list(PropertyAccount.objects.order_by("pk").values()), published)

                placed.unlink()
                self.publish("load_brazos_cad")

                self.assertEqual(PropertyAccount.objects.get().assessed_value, VALUE)
                failed.refresh_from_db()
                self.assertEqual((failed.status, failed.errors), ("failed", [message]))
