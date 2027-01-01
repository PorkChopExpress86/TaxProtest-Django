# What the tests in this folder need on Linux. `scripts/dc shell-tests` builds it, without a build context.
# The FROM line is the Python one of the root Dockerfile, so that one Dependabot pull request updates both;
# test_base_image_pins.py compares them.
FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
    git \
    jq \
    nodejs \
    procps \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home tester
