"""Beat keeps its schedule file in a named volume of its own (#743).

Celery's schedule is an SQLite database in WAL mode, which maps a file beside it into memory. In a
folder that Docker Desktop shares from Windows, such a mapping kills beat with SIGBUS as it starts.
The file has to outlive the container too: beat reads from it when each task last ran.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

import yaml
from django.test import SimpleTestCase

from taxprotest.tests.test_postgres_shared_memory import (
    COMPOSE,
    PRODUCTION_COMPOSE,
    ROOT,
    _ComposeLoader,
)

SETTING = "CELERY_BEAT_SCHEDULE_FILENAME"


def _compose(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)


def _schedule_volume() -> tuple[str, PurePosixPath]:
    """The volume that holds beat's schedule file, and where beat mounts it."""
    beat = _compose(COMPOSE)["services"]["beat"]
    settings = dict(line.split("=", 1) for line in beat["environment"])
    folder = PurePosixPath(settings[SETTING]).parent
    for mount in beat["volumes"]:
        source, target = mount.split(":")[:2]
        if PurePosixPath(target) == folder:
            return source, folder
    raise AssertionError(f"beat mounts nothing at {folder}")


class BeatScheduleVolumeTests(SimpleTestCase):
    def test_the_schedule_file_is_in_a_volume_of_the_project(self):
        volume, folder = _schedule_volume()
        volumes = _compose(COMPOSE)["volumes"]

        self.assertFalse(folder.is_relative_to("/app"), "the checkout is mounted there")
        # A folder of the host starts with "." or "/" and is never declared.
        self.assertIn(volume, volumes)
        # A fixed name or an external volume would be shared with a throwaway stack.
        self.assertFalse({"name", "external"} & set(volumes[volume] or {}))

    def test_celery_takes_the_place_of_the_file_from_the_setting(self):
        # In a new process: this one imported the Celery app without the setting.
        place = "/somewhere/else/celerybeat-schedule"
        code = "from taxprotest.celery import app; print(app.conf.beat_schedule_filename)"
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env={**os.environ, SETTING: place},
            capture_output=True,
            text=True,
            check=True,
        )

        self.assertEqual(result.stdout.strip(), place)

    def test_production_leaves_the_schedule_file_where_it_is(self):
        production = _compose(PRODUCTION_COMPOSE)
        beat = production["services"]["beat"]
        volume, _ = _schedule_volume()

        self.assertEqual([line for line in beat["environment"] if line.startswith(SETTING)], [])
        self.assertNotIn("volumes", beat)
        self.assertNotIn(volume, production["volumes"])

    def test_any_user_can_write_to_a_new_volume(self):
        # A new volume takes over the mode of the image's folder at the mount point, and the user
        # of the Compose file can be one that the image does not know.
        _, folder = _schedule_volume()
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        stage = re.split(r"^FROM .* AS production$", dockerfile, flags=re.MULTILINE)[1]
        as_root = stage.split("\nUSER ")[0]

        modes = re.findall(rf"^RUN install -d -m (\d+) {folder}$", as_root, flags=re.MULTILINE)

        self.assertEqual(len(modes), 1, f"the production image does not create {folder}")
        self.assertTrue(int(modes[0], 8) & 0o002)
