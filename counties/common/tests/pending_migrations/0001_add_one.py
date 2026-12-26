"""A data migration that is not safe to repeat. ``test_migrate_in_turn.py`` makes its table."""

from django.db import migrations


class Migration(migrations.Migration):
    operations = [migrations.RunSQL("UPDATE migrate_in_turn_test SET total = total + 1")]
