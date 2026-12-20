"""Promote ImportCandidate.property_source_year from evidence JSONB."""

from django.db import migrations, models


def backfill_property_source_year(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            """
            UPDATE data_importcandidate
            SET property_source_year = (evidence->>'property_source_year')::integer
            WHERE property_source_year IS NULL
              AND jsonb_typeof(evidence->'property_source_year') = 'number'
              AND (evidence->>'property_source_year') ~ '^-?[0-9]+$'
              AND (evidence->>'property_source_year')::numeric BETWEEN -2147483648 AND 2147483647
            """
        )
        return
    model = apps.get_model("data", "ImportCandidate")
    alias = schema_editor.connection.alias
    for candidate in model.objects.using(alias).filter(property_source_year__isnull=True).iterator():
        value = candidate.evidence.get("property_source_year") if isinstance(candidate.evidence, dict) else None
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and -2_147_483_648 <= value <= 2_147_483_647
        ):
            candidate.property_source_year = value
            candidate.save(using=alias, update_fields=["property_source_year"])


class Migration(migrations.Migration):

    dependencies = [
        ("data", "0029_propertyrecord_lat_lon_partial_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="importcandidate",
            name="property_source_year",
            field=models.IntegerField(null=True, blank=True),
        ),
        migrations.RunPython(backfill_property_source_year, migrations.RunPython.noop),
    ]
