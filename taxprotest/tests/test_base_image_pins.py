"""The Dockerfiles name every base image by digest, so only a commit can change one (#301)."""

from __future__ import annotations

import platform
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
#: The image of `scripts/dc shell-tests`.
SHELL_TESTS_DOCKERFILE = ROOT / "scripts" / "tests" / "Dockerfile"
# "<name>:<version>-slim-<Debian release>@sha256:<digest>"
PINNED = re.compile(
    r"(?P<name>[\w./-]+):(?P<version>[\d.]+)-slim-(?P<debian>[a-z]+)@sha256:[0-9a-f]{64}"
)


def external_images(dockerfile: str) -> list[str]:
    """The images the FROM lines take from a registry, not from an earlier stage."""
    images: list[str] = []
    stages: set[str] = set()
    for line in dockerfile.splitlines():
        words = line.split()
        if not words or words[0].upper() != "FROM":
            continue
        image, *alias = [word for word in words[1:] if not word.startswith("--")]
        if image.lower() not in stages:
            images.append(image)
        if alias:
            stages.add(alias[-1].lower())
    return images


def unpinned_images(dockerfile: str) -> list[str]:
    return [image for image in external_images(dockerfile) if not PINNED.fullmatch(image)]


class BaseImagePinTests(SimpleTestCase):
    def test_every_external_image_has_a_tag_and_a_digest(self):
        dockerfile = DOCKERFILE.read_text(encoding="utf-8")

        self.assertTrue(external_images(dockerfile), "no FROM line found; this would prove nothing")
        self.assertEqual(unpinned_images(dockerfile), [])

    def test_the_shell_tests_run_on_the_same_python_image(self):
        images = external_images(DOCKERFILE.read_text(encoding="utf-8"))
        python_images = [image for image in images if image.startswith("python:")]

        # The tag and the digest: a change of only the digest must reach both files too.
        self.assertEqual(
            external_images(SHELL_TESTS_DOCKERFILE.read_text(encoding="utf-8")), python_images
        )

    def test_an_image_without_a_digest_is_found(self):
        digest = "@sha256:" + "0" * 64
        dockerfile = f"""
            FROM rust:1.100.1-slim-trixie{digest} AS builder
            FROM python:3.14.11-slim-trixie AS base
            from --platform=linux/amd64 debian:13.8-slim-trixie as tools
            FROM python{digest} AS untagged
            FROM base AS development
        """

        self.assertEqual(
            unpinned_images(dockerfile),
            ["python:3.14.11-slim-trixie", "debian:13.8-slim-trixie", f"python{digest}"],
        )

    def test_all_images_are_on_one_debian_release(self):
        images = external_images(DOCKERFILE.read_text(encoding="utf-8"))
        releases = {match["debian"] for image in images if (match := PINNED.fullmatch(image))}

        # An hcad_fast wheel built against a newer glibc than the Python image's does not load.
        self.assertEqual(releases, {platform.freedesktop_os_release()["VERSION_CODENAME"]})

    def test_the_python_tag_names_the_version_its_digest_runs(self):
        # Docker ignores the tag beside a digest, so a new tag with the old digest changes nothing.
        images = external_images(DOCKERFILE.read_text(encoding="utf-8"))
        versions = [
            match["version"]
            for image in images
            if (match := PINNED.fullmatch(image)) and match["name"] == "python"
        ]

        self.assertEqual(versions, [platform.python_version()])
