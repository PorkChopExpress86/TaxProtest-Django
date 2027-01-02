# TaxProtest-Django

A Django web app for property tax analysis and comparison across Texas appraisal districts.
Harris County (HCAD), Brazos County (BCAD) and Brazoria County (BCAD) are supported today.

Each county brings its own ETL — different source files, different record layouts — but every
county gets the *same* three pages: property search, comparable properties, and an ARB protest
evidence report. That shared surface lives in `counties/common/`; a county joins by writing an
adapter, not a new set of views and templates.

## Features

- Property search by owner, address, street, or ZIP
- Similar properties ranked by a weighted similarity score (Best match / Highly similar / Good match / OK match / Broad match)
- Building details (sqft, year built, bedrooms, bathrooms, quality, condition, etc.)
- Extra features (pools, garages, patios, etc.)
- GIS coordinates (latitude/longitude) for location-aware results
- Land-only property support with separate scoring weights
- ARB protest evidence report with equity analysis and tax-impact estimate
- CSV export of search results, and CSV and PDF export of the protest report
- Admin ETL pipeline panel with GIS and building import triggers
- Scheduled imports (Celery Beat)
- Health check endpoints (`/healthz/`, `/readiness/`)
- About page (`/about/`)

## Quick start (Docker Compose)

1) Create an environment file with generated secrets

```bash
python3 scripts/env_setup.py
```

On Windows run `python scripts/env_setup.py`: `python3` there can be a link to the Microsoft Store.

This copies `.env.example` to `.env` and generates `DJANGO_SECRET_KEY` and
`POSTGRES_PASSWORD`. Run it again at any time: it keeps real values and only fills missing
ones. `python3 scripts/env_setup.py --rotate` replaces the generated secrets (see
[SETUP.md](docs/guides/SETUP.md#2-create-environment-file)).

2) Start services (web, Postgres, Redis, Celery)

```bash
docker compose up --build
```

App will be available at http://localhost:8020. On an empty database the first start downloads and
imports the Harris data before the app answers; follow it with `docker compose logs -f web`.

Services:
- web (Django)
- postgres (PostgreSQL)
- redis (Redis: the broker, and the counters of the request limits)
- worker (Celery worker)
- beat (Celery Beat scheduler)

## Data imports

> [!WARNING]
> `docker compose exec web` runs a command against the running stack's database. On the deployment
> host that is the live site: read `docs/guides/DATABASE.md` before you run any of these there.

The authoritative import path is `import_all_data`, which enforces residential building and GIS completeness before finishing:

```bash
# Full import
docker compose exec web python manage.py import_all_data

# Validate the current dataset
docker compose exec web python manage.py validate_data
```

`import_all_data` publishes at once when its candidate qualifies, as the first import into an empty
database does. One whose comparison with the published homes needs a review
([ADR-0010](docs/adr/0010-property-publication-reviews-coverage-loss.md)) is held: create a superuser (see [Development](#development)), then
approve and apply the candidate in Django admin. To review one before it is published, see
[Review before publishing](docs/guides/DATABASE.md#review-before-publishing-harris).

Manual stages are available when you need to rerun one part of the import. Property values are loaded
by a full import, not by a stage of their own.

```bash
# GIS coordinates: changes the published rows at once, with no candidate to review
docker compose exec web python manage.py load_gis_data

# Building details, features, and room counts
docker compose exec web python manage.py import_building_data
```

If upgrading an older database that may contain mixed or incomplete rows, preview and apply cleanup with:

```bash
# Preview legacy-row cleanup
docker compose exec web python manage.py reconcile_property_data

# Apply cleanup: deletes the rows the preview counts
docker compose exec web python manage.py reconcile_property_data --apply
```

See `docs/guides/DATABASE.md` for the full ETL guide.

## Usage

1. Browse to http://localhost:8020
2. Search by address, owner, or ZIP
3. Click "Similar" in a result's row to view comparable properties

Similarity scoring uses weighted factors for residential properties (Harris weights shown):

| Factor | Weight |
|---|---|
| Living area | 24% |
| Bedrooms | 14% |
| Bathrooms | 12% |
| Land size | 10% |
| Quality | 10% |
| Age | 8% |
| Condition | 6% |
| Stories | 4% |
| Building character | 4% |
| Extra features | 4% |
| Distance | 4% |

Brazos has no separate condition rating and scores one 16% quality factor instead. Candidates must lie within the search radius (default 10 miles), and distance also scores as a 4% factor. Properties with no building facts on either side use a separate weight set (land size 80%, features 10%, distance 10%). See `docs/guides/SIMILARITY.md`.

Match labels: **Best match** (≥84) · **Highly similar** (≥70) · **Good match** (≥52) · **OK match** (≥36) · **Broad match** (<36)

## Development

Project layout:

```
taxprotest/               # Django project (settings, URLs, Celery, site-wide views)
  var/                    #   schedule file of a Celery beat that runs without Compose
counties/
  common/                 # Shared web layer: contracts, analysis, charts, views, exports
  harris/                 # Harris County (HCAD): models, ETL, similarity, adapter
    var/                  #   downloads, extracted source files, ETL logs, reports
  brazos/                 # Brazos County (BCAD): models, ETL, similarity, adapter
    var/                  #   downloads, extracted source files
  brazoria/               # Brazoria County (BCAD): models, ETL, similarity, adapter
    var/                  #   downloads, extracted source files
templates/                # HTML templates (Tailwind); counties/ holds the shared pages
scripts/                  # Entrypoint, setup, deploy, dev container (dc)
docker-compose.yml        # Docker services
```

Each county's downloaded and extracted data lives inside that county's app directory, under
`counties/<slug>/var/`. Nothing large lands in the project root. Every directory can be
redirected with an environment variable (`HCAD_DOWNLOAD_DIR`, `BCAD_EXTRACT_DIR`, …) — see
`taxprotest/runtime_paths.py`.

### Adding a county

1. Create `counties/<slug>/` as a Django app with its own models, ETL commands, and similarity scoring.
   Add it to `INSTALLED_APPS`, register the county in its `AppConfig.ready()` as
   `counties/brazos/apps.py` does, and add it to `COUNTY_RUNTIME_SPECS` in `taxprotest/runtime_paths.py`.
2. Write `counties/<slug>/adapter.py`: a `CountyProfile` (labels, search fields, table columns, and
   the **Value basis** of `CONTEXT.md`) plus a `CountyAdapter` translating your models into the neutral
   `Subject` / `Comp` records.
3. Add `counties/<slug>/urls.py` calling `county_urlpatterns(adapter)`, and include it from
   `taxprotest/urls.py`.

Search, comparables, protest report, CSV, and PDF all come for free. Add your adapter to `ADAPTERS`
in `counties/common/tests/test_shared_pages.py`, which asserts that each one exposes the same route set.

Write a migration in the dev container. The running stack applies new ones each time it starts:

```bash
scripts/dc python manage.py makemigrations
```

These act on the running stack, which on the deployment host is the live site:

```bash
docker compose exec web python manage.py shell
docker compose exec web python manage.py migrate
docker compose exec web python manage.py createsuperuser
docker compose logs -f web
docker compose logs -f worker
docker compose logs -f beat
```

### Dev tooling (format, lint, types)

- Pre-commit hooks: Black, Ruff, EOF/trailing whitespace fixers
- Types: mypy with django-stubs, inside the dev container

Install the hooks once on the host. They need only `pre-commit`, which gets its own Black and Ruff:

```bash
pip install pre-commit
pre-commit install
```

Run manually:

```bash
pre-commit run --all-files
scripts/dc mypy taxprotest counties
```

Python packages are locked in `requirements/`. To add or update one, see "Updating Python
packages" in `docs/guides/DEPLOYMENT.md`.

### Tests

```bash
scripts/dc pytest -q
scripts/dc check   # ruff, black, mypy, migrations
```

These run against a development Postgres of their own, never the running stack's. See
`docs/guides/WORKTREES.md`.

## Documentation

- `docs/guides/SETUP.md` — installation and configuration
- `docs/guides/DEPLOYMENT.md` — production deployment, GitHub Actions, and reverse proxy setup
- `docs/guides/DATABASE.md` — database schemas, imports, and ETL processes (Harris & Brazos)
- `docs/guides/BRAZORIA.md` — Brazoria County sources, commands, runtime config and limitations
- `docs/guides/GIS.md` — GIS data handling and location features
- `docs/guides/SIMILARITY.md` — similarity scoring algorithm and pure-math curves
- `docs/guides/MEASURING_IMPORTS.md` — timing an import and comparing two versions of one
- `docs/hcad_docs/HCAD_DATA_REFERENCE.md` — HCAD data archives, codebooks, and definitions

## AI workflows & Skills

- `docs/ai-workflows.md` — practical guide for AI development workflows in this repo

## Security

- Never commit `.env` files or secrets (enforced via `.gitignore`)
- Rotate Django secret keys if exposed; `DJANGO_SECRET_KEY` is required at runtime
- Celery serializers are locked down to `json` to prevent insecure deserialization
- Use `scripts/bw_backup.py` to securely back up `.env` into your Bitwarden vault (`Environment files` folder)

## License

See LICENSE for details.

---

Made for property tax analysis in Texas.
