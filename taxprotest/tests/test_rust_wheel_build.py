"""The image build compiles hcad_fast from its own source, not from another build's (#479)."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"
# Cargo's downloads. Cargo.lock names their versions and checksums, so builds can share them.
DOWNLOAD_CACHES = {"/usr/local/cargo/registry", "/usr/local/cargo/git"}


def cache_mounts(dockerfile: str) -> list[str]:
    """Where each cache mount of the build is, as the Dockerfile writes it."""
    targets: list[str] = []
    for mount in re.findall(r"--mount=(\S+)", dockerfile):
        options = dict(option.partition("=")[::2] for option in mount.split(","))
        if options.get("type") == "cache":
            places = [options[key] for key in ("target", "dst", "destination") if key in options]
            targets.append(places[0] if places else mount)
    return targets


class RustWheelBuildTests(SimpleTestCase):
    def test_builds_share_only_the_cargo_downloads(self):
        # Every build on the host shares a cache mount, also with one that runs at the same time.
        # Cargo goes by file times, so with a shared /build/target it can take another checkout's
        # compiled library for its own.
        mounts = cache_mounts(DOCKERFILE.read_text(encoding="utf-8"))

        self.assertEqual(set(mounts), DOWNLOAD_CACHES)

    def test_a_cache_mount_is_found_however_it_is_written(self):
        dockerfile = """
            RUN --mount=type=cache,target=/build/target maturin build
            RUN --mount=type=cache,sharing=locked,dst=/build \\
                --mount=id=wheel,destination=target,type=cache \\
                --mount=type=bind,target=/source \\
                maturin build
        """

        self.assertEqual(cache_mounts(dockerfile), ["/build/target", "/build", "target"])
