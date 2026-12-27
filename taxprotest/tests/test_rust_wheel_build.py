"""The image build compiles hcad_fast from its own source, not from another build's (#479)."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


class RustWheelBuildTests(SimpleTestCase):
    def test_builds_share_only_the_cargo_downloads(self):
        # With a shared /build/target, builds that run at the same time can overwrite each other's
        # files, and Cargo, which goes by file times, can take another checkout's compiled library
        # for this one's. The mounts are compared as they are written, so a new one of any kind
        # fails here until it is added.
        mounts = re.findall(r"--mount=(\S+)", DOCKERFILE.read_text(encoding="utf-8"))

        self.assertEqual(
            sorted(mounts),
            [
                "type=cache,target=/usr/local/cargo/git",
                "type=cache,target=/usr/local/cargo/registry",
            ],
        )
