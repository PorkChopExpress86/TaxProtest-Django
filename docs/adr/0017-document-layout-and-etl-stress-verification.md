---
status: accepted
---

# Document layout and ETL stress verification

Visual document fidelity and high-volume ETL pipeline stability must be verified
without violating repository architecture boundaries or bloating execution environments.

1. **Document layout verification**: Evidence PDF documents must be verified using
   pure-Python structural stream assertions (page object boundaries, multi-page chunking,
   line count limits, and coordinate bounds) rather than headless browser engines or
   rasterized pixel-diff snapshots. This keeps the Docker image free of native browser
   toolchains while guaranteeing dense protest dossiers never suffer silent line overflows.

2. **ETL stress verification**: County ETL pipelines must use a two-tiered testing model:
   fast synthetic multi-stage candidate generators (thousands of records) inside CI pytest
   to guard chunking, qualification logic, and staging time, accompanied by an on-demand
   operator benchmark of throughput, which each county owns:

   - **Brazos** has the management command `benchmark_brazos_pipeline`, which stages
     high-volume synthetic rows. It takes the real county writer lock and records an Import
     operation; its body and data builder live in the county package (ADR-0022).
   - **Harris** is measured by `scripts/benchmark_harris_etl.py`, on real extracted HCAD
     files in a disposable schema, without the writer lock or an Import operation. It
     replaced the command `benchmark_harris_pipeline` (#235), whose time followed the size
     of the published dataset rather than the rows requested.

   Neither reports memory. The commands once traced it with Python's `tracemalloc`, which
   slowed Brazos runs almost threefold and cannot see what the Rust loader allocates.

   The synthetic tests do not guard memory either. Import memory grows with row count in both
   counties and is deliberately left unguarded (#267).

   **Amended 2026-12-31 (#716):** a third way measures a whole import. `scripts/measure_imports/`
   has one command file for each county, which that county owns, and a harness that names no
   county. It runs the real import command on real files, in a database of its own, and reports
   seconds by group and the peak resident memory of the import's process. The kernel takes that
   peak from outside the process, so it counts what Rust allocates and slows nothing.

   The work of #707 compares this memory by hand, before and after each change: the peak of a
   whole import may not rise. CI still does not guard memory.

3. **Deployment readiness verification**: Deployments must verify migration currency,
   database schema accessibility across all county tables, and Celery beat schedule bindings
   both as a management check command and as a post-deploy verification step.

   **Amended 2026-12-26 (#477):** the check does not cover every county table. It verifies that a
   fixed list of core tables exists, `CORE_TABLES` in `check_deployment_readiness`: users, the main
   property table of each county, import operations and import candidates. The list stays fixed until
   a third county exists (ADR-0022). The check also verifies that the static files are collected.

   **Amended 2026-12-29 (#619):** the third county, Brazoria, has arrived, and its property table is in
   `CORE_TABLES`. The list stays a small fixed one, to which each new county is added (ADR-0022).
