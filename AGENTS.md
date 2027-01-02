# TaxProtest-Django agent guide

TaxProtest-Django is a Django application for Texas property-tax protest analysis. Harris, Brazos
and Brazoria use county-owned ingestion and data models behind one shared search, comparables, and
protest report surface.

## Start with the relevant source of truth

- Architecture, domain language, or ETL policy: read `CONTEXT.md`, the applicable accepted records
  in `docs/adr/`, and `docs/agents/domain.md`. An ADR records a decision, not proof that its
  implementation is complete. Surface conflicts and leave undocumented policy unresolved.
- Setup, services, data imports, or project layout: use `README.md` and the matching guide under
  `docs/guides/`; verify commands against `docker-compose.yml` or `Makefile` before relying on prose.
- Similarity behavior: use `docs/guides/SIMILARITY.md` and the county implementation/tests.
- HCAD source fields: use `docs/hcad_docs/HCAD_DATA_REFERENCE.md` and the importer tests.
- Reproducing or testing a county import: start from the test cases in
  `counties/harris/tests/hcad_imports.py`, whose docstring has the rules for source files, from
  `BcadArchiveTestCase` in `counties/brazos/tests/test_bcad_archives.py`, or, for Brazoria, from the
  source-file builders in `counties/brazoria/tests/helpers.py`.
- What an import command needs, reuses, replaces and publishes, and how the counties differ:
  `docs/guides/import-facts/README.md`.
- Timing an import, or showing that a change to one leaves every stored row as it was:
  `docs/guides/MEASURING_IMPORTS.md`.
- Code review: use the saved workflow `review-branch` (Standards, Spec and Correctness reviewers, then a
  skeptic for each that found something, shared by those that name the same file) on a worktree
  of the branch under review, per `docs/guides/WORKTREES.md`. The repository owner has approved running it without asking first. The header
  comment of `.claude/workflows/review-branch.js` lists its arguments. Where you cannot run workflows,
  give the file's standards, spec and correctness briefs to separate reviewers, or only its text brief
  to one when nothing but text changed since the last review, and its text and spec briefs to two when
  the whole branch changes only text. Give the rules in the file's `COMMON` with each brief.
  When the text reviewer says that code changed, give the briefs that have not run to reviewers too.
- Writing code: read `CODING_STANDARDS.md` first; the review checks the branch against it.
- Building an issue, or several in one pull request: `docs/agents/building-an-issue.md`, from the claim to the deploy. Reading,
  triaging or filing one: `docs/agents/issue-tracker.md`; labels: `docs/agents/triage-labels.md`.
- Writing an agent brief or a ticket, also under a skill that has a brief format of its own: read
  `docs/agents/writing-a-ticket.md` first.

Edit and commit only in a worktree (`docs/guides/WORKTREES.md`, "Creating a worktree"). The deployment host
is the computer whose main checkout has the folder `.deploy-state/`. Any other `taxprotest-*` stack is a local
copy: a merge does not update it (`scripts/update-local` does), and it says nothing about production. On the
deployment host the main checkout is production: the live `taxprotest-*` containers run its files,
and a deploy can reset it, which discards uncommitted edits. Preserve unrelated work, runtime data,
databases, and secrets.

## Load-bearing architecture

- County ETL stays county-owned under `counties/harris/`, `counties/brazos/` or
  `counties/brazoria/`. Do not introduce a generic cross-county ETL framework.
- The county-neutral web surface stays in `counties/common/`. Add county web behavior through a
  `CountyAdapter` and `CountyProfile`, not county-specific search, comparables, report views, or
  copies of shared templates.
- Django app labels are pinned: Harris is `data`, Brazos is `brazos_cad`, Brazoria is
  `brazoria_cad`, and common template-tag discovery is `counties_common`. Preserve table names,
  migration ownership, content types, and historical references such as `data.PropertyRecord`.
- `AssessmentHistory`, `TaxUnitRate` and `PropertyJurisdictionExemption`
  (`counties/common/tax_models.py`) hold every county's rows. Pass `county=` on every read and write: a
  write without it is stored as Harris and a read without it mixes counties, both without an error.
- Runtime files go under `counties/<slug>/var/`; get the paths from `taxprotest/runtime_paths.py`.

## Data invariants

- Harris search, comparables and reports read `PropertyRecord.objects.queryable()` only: residential
  and data-ready.
- Harris property, building and parcel imports run through `run_harris_import(HarrisImportRequest)` in
  `counties/harris/etl_pipeline/`; commands and Celery tasks are adapters. The exception,
  `load_gis_data`, changes the published rows at once, with no candidate to review.
- A Celery task that moves or is renamed keeps the name `beat_schedule` uses, or the schedule changes
  with it: the tests can miss a mismatch.
- Candidate preparation, publication, admin apply, and recovery run through the shared Candidate
  lifecycle (ADR-0018). That code reaches a county only through its registration (ADR-0022); guard
  tests reject county names and imports there. Before changing `candidate_lifecycle.py`,
  `candidate_transitions.py` or `import_{audit,review,states,writers}.py` in `counties/common/`, read
  `.agents/skills/candidate-lifecycle-verification/SKILL.md`.
- Tax rates are stored as fractions (`0.00878300` means `0.878300%`). A base
  `PropertyJurisdictionExemption` row holds the gross value: do not pre-net it. Read a cap through
  `counties/common/cap_status.py`, not from `cap_account`, whose values differ by county.

## Running tests and quality gates

Run all Django, pytest, lint, type, migration, and Celery commands inside Docker rather than host
Python. Use `scripts/dc`: it runs them against a development Postgres of its own and gives each
test run its own database (see `docs/guides/WORKTREES.md`).

On the deployment host, plain `docker compose` commands in the main checkout act on the live stack,
and so do the `make` targets that call them: `make down` stops the site. With
`-f docker-compose.yml` alone, `up` or `run` recreates the live database container. Use `scripts/dc`
instead, or `scripts/throwaway-stack` to try a guide's commands or what `scripts/entrypoint.sh` does; if
you do need the live stack, preview with `docker compose --dry-run`.

- Focused tests: `scripts/dc pytest path/to/test_module.py -q`. Add `--show-capture=all` to see a
  failure's logs. For all the tests of a county or of `counties/common`, add `-n 4 --dist loadfile`:
  one at a time they can take more than 4 minutes.
- Tests of the host scripts, in `scripts/tests/`: `scripts/dc shell-tests [test_ticket.sh ...]` runs them on Linux.
- Guard tests read source text, so a deletion, move, or rename can break one far from the edited
  module. `scripts/dc guards` runs only these.
- To show that tests guard a check, break it one way at a time with `scripts/mutants.py`; its
  docstring has the format.
- Quality gates: run `scripts/dc gates` (format, guard tests, lint, types, migrations) in the background, without
  a time limit: it can take several minutes. They passed only when its last line is
  `scripts/dc gates: passed: ...`. Without that line or `scripts/dc gates: FAILED: ...`, the run did not
  finish. For `crates/hcad_fast/`, also run `scripts/dc rust-check`.
- Full suite: push the branch and wait for its CI run with `scripts/ci-wait` rather than running the
  whole suite locally.

## Delivery

- Work is not finished until what it created is gone: containers, volumes, worktrees and branches. When its
  branch is merged and deployed, or you abandon it, follow "After the merge" in `docs/guides/WORKTREES.md`,
  for review and test worktrees too. Remove only what you created, unless the user asks you to clean up
  more, and never with a `docker ... prune` command. Name in your last message whatever is left and why.
- Merging to `main` deploys to production (`.github/workflows/deploy.yml`), so time it as a release.
  A change to stored import evidence, such as a readiness rule, follows the ADR-0024 release rule:
  merge it with the option `--no-candidates <county>` of `scripts/ticket`, which stops when a candidate of
  that county waits.
- To see the live site's open candidates and running import, and each county's published tax year and number of
  tax rates for each year, run `scripts/production-status` on any computer. It only reads.
