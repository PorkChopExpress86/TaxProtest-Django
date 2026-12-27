"""An image build shares nothing that Cargo writes with the other builds of the host."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


class RustWheelBuildTests(SimpleTestCase):
    def test_builds_share_no_mount(self):
        # With a shared /build/target, Cargo, which goes by file times, can take another checkout's
        # compiled library for this one's (#479). With shared downloads, builds that unpack the same
        # crate at the same time fail (#492). A new mount of any kind fails here.
        mounts = re.findall(r"--mount=(\S+)", DOCKERFILE.read_text(encoding="utf-8"))

        self.assertEqual(mounts, [])
