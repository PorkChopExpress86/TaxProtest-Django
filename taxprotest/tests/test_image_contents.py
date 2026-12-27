"""The production image holds no runtime data of the host it is built on (#502)."""

from __future__ import annotations

from pathlib import Path

from django.test import SimpleTestCase

DOCKERIGNORE = Path(__file__).resolve().parents[2] / ".dockerignore"


class ImageContentsTests(SimpleTestCase):
    def test_the_build_leaves_out_every_folder_of_runtime_data(self):
        # Naming folders inside var/ let a new one, with 1 GB of archives, into every image.
        lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()

        for folder in (
            "counties/*/var/",
            "var/",
            "taxprotest/var/",
            "downloads/",
            "data/cad_downloads/",
        ):
            with self.subTest(folder=folder):
                self.assertIn(folder, lines)
        # Such a line would bring files back.
        self.assertEqual([line for line in lines if line.startswith("!")], [])
