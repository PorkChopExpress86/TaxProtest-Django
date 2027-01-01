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

**Amended 2027-01-01 (#707, #723):** the boundary is no longer Harris alone. The name of the crate stays,
and there is no second one.

- **In:** the PACS files of the Brazos and Brazoria property imports, the files of the three assessment-history
  imports, and the large files of `import_hcad_jur_exempt`. Each moves with a ticket of its own, and until then
  its Python reader is the only one for it. The Brazos land file was the first (#723), and the other files of its property import (#724) and those of Brazoria's (#725) followed. There is no fallback and no
  switch: the change that moves the last user of a Python reader removes that reader.
- **Shared by Brazos and Brazoria:** `PacsReader`, which knows the PACS format and no county. It reads in blocks,
  decodes latin-1, finds the line ends and the file's record length, joins a record that a line break has split,
  cuts the fields, reads exact numbers, tells copies from conflicting rows, and writes `COPY` text.
- **Owned by each county, in Python:** the layout, the rules of its values, its roll-ups, and what a problem means. The
  reader reports each problem with the record's number and first line, and refuses nothing. So the strict property
  import can stop at the first one, and the tolerant history import can count them.
- **Values are those of the Python code before it**, never through floating point. Harris's number handling goes
  through it and is not reused.
- **Out: map data.** The library that reads it is compiled code already. On Brazoria's parcel file, from a copy inside the
  container, it read the few columns that the import needs in 4.4 s, and the Rust crate `shapefile` read all columns in
  7.5 s. Harris's layer is a file geodatabase, which that crate does not read. What was slow was the folder that Docker
  Desktop shares from Windows: that file took 191 s from there and 21 s from the copy, and Brazos's 341 s and 8 s.
- Web similarity stays out, as above.
