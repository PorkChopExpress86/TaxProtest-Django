---
status: accepted
---

# Harris ETL flat-file parsing uses an in-repo Rust PyO3 extension

Profiling the real Harris County dataset (1.17M properties, 13.7M flat-file lines across
~1.67 GB) showed Python spending ~59 s in `FixturesAggregator`, `row_reader`, and
`CopyPersistenceAdapter._copy_value` while raw disk read plus SHA-256 took ~3.1 s. Web
latency and similarity math were not CPU-bound in Python (pure-Python similarity scoring
took ~15.6 ms per 500 pairs; SQL queries, a 131 MB `ImportCandidate.evidence` TOAST read,
and unindexed search/spatial scans dominated web requests).

Hot-path Harris ETL parsing and `COPY`-buffer formatting will live in an in-repo Rust
crate (`crates/hcad_fast/`) exposed to Python via PyO3 and built as a wheel with
`maturin` in a multi-stage `Dockerfile` builder stage. Django remains the sole
orchestrator of `run_harris_import`, candidate staging, coverage review, publication,
and recovery; the crate owns only pure file parsing, fixture aggregation, and
`COPY`-escaped UTF-8 emission.

## Considered options

- **Standalone Rust CLI subprocess**: rejected to avoid extra IPC, temp-file lifecycle,
  and separate binary versioning between Python and Rust.
- **Permanent runtime Python fallback (`try: import ... except ImportError:`)**: rejected
  because dual runtime paths drift and silently hide broken wheel builds; the extension
  is mandatory in Docker, CI, and production. The existing Python implementation stays
  as a parity test oracle until the first Rust-backed Harris import succeeds in
  production, after which it is removed.
- **Rewriting web views or similarity scoring in Rust**: rejected because profiling
  proved PostgreSQL query plans and the TOASTed `evidence` column limit those paths.

## Consequences

- `Dockerfile` adds a Rust builder stage to compile the wheel while keeping the runtime
  image on `python:3.14-slim`.
- `scripts/deploy.sh` adds `^crates/` to `FULL_PATTERNS` so crate edits trigger image
  rebuilds, and CI runs `cargo fmt --check`, `cargo clippy`, and `cargo test`.

  **Amended 2026-12-28 (#549):** `FULL_PATTERNS` is gone. Crate edits still trigger image rebuilds,
  because `SKIP_PATTERNS` does not match them. Markdown files and `tests/` folders under `crates/` do
  not.

- v1 covers Harris `FixturesAggregator` and `row_reader` (`real_acct`, `building_res`,
  `extra_features`) emitting `COPY`-ready UTF-8 bytes only. Brazos (`pacs.py`), GIS
  (`Parcels.gdb`), and web similarity stay out of scope until measured separately.
- Rust output must match the Python reference byte-for-byte on loaded/invalid/skipped
  counts, duplicate-fixture conflict semantics, `latin-1` / `QUOTE_NONE` parsing, and
  ADR-0024 evidence digests.
- Finalizing the crate layout is gated on an isolated end-to-end staging benchmark
  comparing parse, `COPY`, index build, and GIS inspection times.
- Refined by ADR-0028: `hcad_fast` now also owns Harris source validation's lossless-read,
  range, column-fit, and source-year rules, replacing Python `_inspect_layout`.

**Amended 2026-12-28 (#533):** the condition for removing the Python implementation was met: a
Rust-backed Harris import was published in production on 2026-12-27. Both translators gave the same
bytes and counts for the files of the newest published import (#532), and the Python one is gone.
`hcad_fast` is the only translator, and its tests hold the expected output as literals.
