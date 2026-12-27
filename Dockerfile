# Base images are named by digest, so a rebuild uses the same ones until a commit changes a FROM
# line. Docker goes by the digest alone; the tag says which version it is and tells Dependabot
# what to update. docs/guides/DEPLOYMENT.md, "Updating the base images", has the steps.

# Stage 1: build the mandatory hcad_fast Rust PyO3 wheel (ADR-0026).
# The wheel runs in the Python image below, so both images must be on the same Debian release
# and glibc: trixie (13), GLIBC 2.41.
FROM rust:1.100.1-slim-trixie@sha256:bdf548b9314415469f081d13981d641e7720fb716ca288af2006993cdf8fd819 AS rust-builder

WORKDIR /build

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --break-system-packages maturin==1.16.0

COPY Cargo.toml Cargo.lock /build/
COPY crates /build/crates

# No cache mount for /build/target: every build on the host would share it, and Cargo goes by file
# times, so it could take another checkout's compiled library for this one's (#479).
ENV CARGO_TARGET_DIR=/build/target
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    maturin build --release --locked --manifest-path crates/hcad_fast/Cargo.toml --out /wheels

# Stage 2: what the development and production images share: Python 3.14 slim, the system
# packages, the runtime lock and the hcad_fast wheel (no compilers or rustc/cargo shipped).
# Keep mypy.ini python_version equal to this; ruff/black targets must not exceed it.
FROM python:3.14.11-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76 AS base

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Set work directory
WORKDIR /app

# Install system dependencies
# p7zip-full: some past-year BCAD certified archives use DEFLATE64 compression
# (confirmed: the 2023 export), which Python's stdlib zipfile cannot decompress
# (NotImplementedError) -- import_brazos_assessment_history falls back to `7z`
# for exactly those archives, trying the stdlib path first everywhere else.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
    postgresql-client \
    p7zip-full \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first so crate edits do not invalidate this layer. Only wheels
# whose hashes are in the lock; scripts/lock-requirements writes it.
COPY requirements/runtime.txt /app/requirements/
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements/runtime.txt

# Install the compiled hcad_fast extension wheel. It is built above, so no lock lists it.
COPY --from=rust-builder /wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels

# Stage 3: the image of the taxprotest-dev service, for tests, linting and type checks. Compose
# mounts the checkout at /app, so it needs no copy of the project.
FROM base AS development

COPY requirements/dev.txt /app/requirements/
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements/dev.txt

# Stage 4: the image that serves the site. It must stay the last stage: the Compose services
# that name no target build that one.
FROM base AS production

# Create the app user before copying so files land correctly owned. A later
# `chown -R /app` would rewrite every file into a second copy-on-write layer,
# doubling the image; --chown on the COPY sets ownership as the layer is built.
RUN addgroup --system django && adduser --system --ingroup django django

# Copy project
COPY --chown=django:django . /app/

# Collect static files during build so reverse proxies can serve them directly.
# This runs as root, so hand the output back to django -- staticfiles/ is a
# couple of MB, unlike a recursive chown over all of /app.
RUN DJANGO_SECRET_KEY=dummy python manage.py collectstatic --noinput || true \
    && chown -R django:django /app/staticfiles

# Download and extract data during build.
# Set SKIP_DATA_DOWNLOAD=1 (via --build-arg or docker-compose build.args) to skip
# for faster dev/CI builds. Production builds should leave this at 0.
ARG SKIP_DATA_DOWNLOAD=0
RUN if [ "$SKIP_DATA_DOWNLOAD" = "0" ]; then \
        python scripts/build_time_download.py && \
        cp -r /app/counties/harris/var/downloads /hcad_downloads_baked && \
        date -u +%Y%m%dT%H%M%SZ > /hcad_downloads_baked/.build_stamp; \
    fi

# Expose port
EXPOSE 8000

# /app is already owned by django via COPY --chown above; only the build-baked
# archives (written by root in the RUN above) still need their ownership fixed.
RUN if [ -d /hcad_downloads_baked ]; then chown -R django:django /hcad_downloads_baked; fi

# Switch to the non-root user
USER django

# Run the application with Gunicorn for production readiness
# Run the entrypoint script
ENTRYPOINT ["/app/scripts/entrypoint.sh"]
