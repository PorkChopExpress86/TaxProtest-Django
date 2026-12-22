"""The production Compose file keeps the live database out of Compose's reach."""

from __future__ import annotations

import yaml
from django.test import SimpleTestCase

from taxprotest.tests.test_postgres_shared_memory import PRODUCTION_COMPOSE, _ComposeLoader


class ProductionDatabaseVolumeTests(SimpleTestCase):
    def test_compose_does_not_own_the_database_volume(self):
        # Compose never deletes an external volume, so ``docker compose down -v`` keeps it.
        compose = yaml.load(PRODUCTION_COMPOSE.read_text(), Loader=_ComposeLoader)

        self.assertIs(compose["volumes"]["pgdata"].get("external"), True)
        # The name Compose gave the volume while it still owned it.
        self.assertEqual(compose["volumes"]["pgdata"]["name"], "${COMPOSE_PROJECT_NAME}_pgdata")
