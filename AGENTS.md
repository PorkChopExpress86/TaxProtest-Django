# TaxProtest-Django agent guide

TaxProtest-Django is a Django application for Texas property-tax protest analysis. Harris and
Brazos use county-owned ingestion and data models behind one shared search, comparables, and protest
report surface.

## Start with the relevant source of truth

- Architecture, domain language, or ETL policy: read `CONTEXT.md`, the applicable accepted records
  in `docs/adr/`, and `docs/agents/domain.md`. An ADR records a decision, not proof that its
  implementation is complete. Surface conflicts and leave undocumented policy unresolved.
- Setup, services, data imports, or project layout: use `README.md` and the matching guide under
  `docs/guides/`; verify commands against `docker-compose.yml` or `Makefile` before relying on prose.
- Similarity behavior: use `docs/guides/SIMILARITY.md` and the county implementation/tests.
- HCAD source fields: use `docs/hcad_docs/HCAD_DATA_REFERENCE.md` and the importer tests.
- Code review: run the saved workflow `review-branch` with the Workflow tool, from a worktree on the
  branch under review, per `docs/guides/WORKTREES.md`. The repository owner wants it for every branch
  review, in place of the `code-review` skills, so it needs no further go-ahead.
  `.claude/workflows/review-branch.js` lists its arguments. Without that tool, give the file's
  Standards, Spec and Correctness briefs to separate reviewers.
- Building, triaging or filing an issue: start with `docs/agents/issue-tracker.md`. It says how to
  read an issue, check that it is open and unclaimed, and claim it. Labels:
  `docs/agents/triage-labels.md`.

Check `git status` first and preserve unrelated work, runtime data, databases, and secrets.

## Load-bearing architecture

- County ETL stays county-owned under `counties/harris/` or `counties/brazos/`. Do not introduce a
  generic cross-county ETL framework.
- The county-neutral web surface stays in `counties/common/`. Add county web behavior through a
  `CountyAdapter` and `CountyProfile`, not county-specific search, comparables, report views, or
  copies of shared templates.
- Django app labels are pinned: Harris is `data`, Brazos is `brazos_cad`, and common template-tag
  discovery is `counties_common`. Preserve table names, migration ownership, content types, and
  historical references such as `data.PropertyRecord`.
- `AssessmentHistory`, `TaxUnitRate`, and `PropertyJurisdictionExemption` are shared tables whose
  models live in `counties/common/tax_models.py` but whose `Meta.app_label` remains `data`. Scope
  every read and write with `county=`; migrations remain in `counties/harris/migrations/`.
- Runtime artifacts belong under `counties/<slug>/var/` through
  `taxprotest/runtime_paths.py`; Celery beat state belongs under `taxprotest/var/`. Keep downloads,
  extracts, logs, reports, generated databases, and `staticfiles/` out of source control.

## Data invariants

- Harris queryable records satisfy both `is_residential=True` and `is_data_ready=True`.
- Fresh Harris imports cross `run_harris_import(HarrisImportRequest)` in
  `counties/harris/etl_pipeline/`; management commands and Celery tasks are adapters. Keep Celery
  task names and `beat_schedule` synchronized when moving task code.
- Candidate preparation, publication, admin apply, and recovery run through the shared Candidate
  lifecycle (ADR-0018). Shared lifecycle, review, recovery, and admin code reach county behavior
  only through the registered county candidate port and, after a publication, the registration's
  optional history check, whose text becomes a warning (ADR-0022): never branch on a county name or
  import county modules there. Before changing lifecycle, import writer, audit or review code in
  `counties/common/`, read `.agents/skills/candidate-lifecycle-verification/SKILL.md`.
- `refresh_brazos_annual` is the only year-matched certified CAD-plus-GIS publication path.
  `enrich_brazos_coordinates` is a separately thresholded, coordinate-only fallback that preserves
  the actual GIS source year.
- Tax rates are stored as fractions (`0.00878300` means `0.878300%`). A
  `PropertyJurisdictionExemption` base row stores gross value; companion exemption rows store the
  reductions, a fixed amount and then a percentage of what is left. Do not pre-net the base value.
- `AssessmentHistory.cap_account` is county-specific source data, not a portable boolean. Use
  `counties/common/cap_status.py`; do not infer a cap type for counties without a typed source flag.

## Running tests and quality gates

Run all Django, pytest, lint, type, migration, and Celery commands inside Docker rather than host
Python. Use `scripts/dc`: it runs them against a development Postgres of its own and gives each
test run its own database (see `docs/guides/WORKTREES.md`).

The deployment host's main checkout is production: its `taxprotest-*` containers serve the live
site. There, a `docker compose up` or `run` that leaves out `docker-compose.prod.yml` recreates the
live database container. Use `scripts/dc` instead. Plain Compose commands there get that file from
`docker-compose.override.yml`, a server-only link; preview them with `docker compose --dry-run`.

- Focused tests: `scripts/dc pytest path/to/test_module.py -q` (nearest suites live under
  `counties/common/tests/`, `counties/<slug>/tests/`, and `taxprotest/tests/`). Add
  `--show-capture=all` to see a failure's logs.
- Guard tests read source text, so a deletion, move, or rename can break one far from the edited
  module: after such a change also run `scripts/dc guards`. It finishes in seconds.
- To show that tests guard a check, break it one way at a time with `scripts/mutants.py`; its
  docstring has the format.
- Quality gates: run `scripts/dc fmt`, then `scripts/dc check` (runs `ruff check .`,
  `black --check .`, `mypy taxprotest counties`, and `python manage.py makemigrations --check --dry-run`
  in one container). For `crates/hcad_fast/` (ADR-0026), run `scripts/dc rust-check`.
- Full suite: push the branch and inspect the CI run (`ci.yml`) rather than blocking on local
  full-suite Docker runs (`scripts/ci-wait` waits for it); run `git diff --check` before finishing.

## Presentation and delivery

- Shared templates live under `templates/counties/`, extend `templates/base.html`, and use Tailwind
  utilities. Preserve the identical county route set enforced by
  `counties/common/tests/test_shared_pages.py`.
- Use environment variables and `taxprotest/runtime_paths.py`; never hardcode credentials or
  production data.
- Merging to `main` deploys to production (`.github/workflows/deploy.yml`). Time a merge as a
  release; an evidence-changing merge follows the ADR-0024 release rule. To check that rule, run
  `python manage.py check_running_imports` on the live site: it lists each prepared, awaiting-review
  or approved candidate, and marks those that a later publication left out of date. An unmarked one
  can still be refused, when a command changed the live rows in place.
