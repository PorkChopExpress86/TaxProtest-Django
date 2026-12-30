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

3. **Deployment readiness verification**: Deployments must verify migration currency,
   database schema accessibility across all county tables, and Celery beat schedule bindings
   both as a management check command and as a post-deploy verification step.

   **Amended 2026-12-26 (#477):** the check does not cover every county table. It verifies that a
   fixed list of core tables exists, `CORE_TABLES` in `check_deployment_readiness`: users, the main
   property table of each county, import operations and import candidates. The list stays fixed until
   a third county exists (ADR-0022). The check also verifies that the static files are collected.

   **Amended 2026-12-29 (#619):** the third county, Brazoria, has arrived, and its property table is in
   `CORE_TABLES`. The list stays a small fixed one, to which each new county is added (ADR-0022).
