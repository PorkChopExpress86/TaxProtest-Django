"""Python text that goes through ``COPY`` is stored as it was."""

from __future__ import annotations

from django.db import connection
from django.test import TestCase

from counties.harris.etl_pipeline.copy_text import CopyTextStream, escape_copy_text


class CopyTextTests(TestCase):
    def test_every_character_that_copy_reads_as_markup_is_stored(self) -> None:
        values = ["plain", "", "a\tb", "a\nb", "a\rb", "a\\b", "\\N", "\\.", "\\t", "José"]

        with connection.cursor() as cursor:
            cursor.execute("CREATE TEMPORARY TABLE copied (value text) ON COMMIT DROP")
            cursor.copy_expert(
                "COPY copied (value) FROM STDIN WITH (FORMAT text)",
                CopyTextStream(escape_copy_text(value) + "\n" for value in values),
            )
            cursor.execute("SELECT value FROM copied")
            stored = [value for (value,) in cursor.fetchall()]

        self.assertCountEqual(stored, values)
