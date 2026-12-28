---
status: accepted
---

# The Harris translator is the single authority on reading a source cell

Harris source validation used to run a Python `_inspect_layout` pass with its own
header trimming, numeric parsing, range checks, and fixture conflict tracking,
separate from the Rust `hcad_fast` translator used for counts and PostgreSQL
`COPY` loads (ADR-0026). That left concrete divergences where a cell could pass
validation yet be truncated, defaulted, nulled, dropped, or fail at `COPY`
(for example, a blank building number becoming `1`, `3.7` bedrooms truncating to
`3`, `1,985` year built becoming `NULL`, a `bld_num ` header turning every
building into `1`, or `stories` `100` overflowing `Decimal(4,2)`).

Refining ADR-0026, the Rust `hcad_fast` crate now also owns the source
validation gate's cell rules, source-year row check, and per-file row counts:

1. **Lossless read.** Every non-blank cell the import reads must be read by the
   translator without truncating, replacing with a default, turning into `NULL`,
   or dropping the row. Money and decimal fields may still strip `$` and `,`.
   Integer fields accept only exact integers (`3.0` passes; `3.7` and `1,985`
   fail). The extra-feature value `Pending` remains an explicit exemption for
   unappraised features.
2. **Explicit HCAD range rules.** Building number ≥ 1 (blank fails), feature
   number ≥ 0 (0 is a site feature belonging to no building; blank fails),
   fixtures `bld_num` ≥ 1, and account number non-blank and at most 20
   characters.
3. **Database column fit.** Every numeric value must fit its target column's
   range and precision (int32 integers, `Decimal(4,2)` for `stories` and
   `bathrooms`, `Decimal(10,2)` for area/quantity/dimension columns,
   `Decimal(14,2)` for value and parcel area columns).
4. **Translator header resolution.** `real_acct`, `building_res`, and
   `extra_features` headers resolve lowercase without trimming; missing required
   columns and duplicate columns that resolve to the same logical field fail.
   `fixtures.txt` keeps its trimmed header resolution for legacy parity.

   **Noted 2026-12-28 (#544):** source validation also refuses a `fixtures.txt` that lacks a required
   column, or in which no row matches the header layout, as it does the other files. Its header is
   still read with spaces trimmed.
5. **Single count set per file.** `operation.evidence["validation"]` drops
   `translated` and keeps `{"valid", "errors", "files", "database_publication"}`.
   Each `files[]` entry reports `path`, `schema`, `records`, `loaded`,
   `invalid`, `skipped`, and `observed_source_years` (plus existing optional GIS
   keys) from the single Rust pass, including on failed imports when the files
   are readable. `metrics()` sums `files[]` (excluding `fixtures`, which supplies
   room counts rather than persisted rows).
6. **One fixtures file per source.** Because `SourceReading._room_counts` keeps
   only the last fixtures file in path order, a source containing more than one
   fixtures file fails validation with `"<source>: more than one fixtures file"`.

   **Amended 2026-12-27 (#478):** `structural_elem1.txt`, which gives each building's condition, is
   treated the same way: `metrics()` leaves it out, and a source with more than one fails validation.
   The file is optional and adds a `files[]` entry only when a source has it. Its unusable rows are
   counted as `invalid` and never fail an import: the condition is then unknown.
7. **Source-year row check in the same pass.** `validate_dataset` accepts an
   optional `expected_year` and validates `yr`/`tax_year` in the same streaming
   read, avoiding a second full Python pass over the multi-gigabyte extract.

## Considered options

- **Keep Python `_inspect_layout` as an independent check**: rejected because
  unlinked rule sets already drifted in 14 verified ways and paid a second full
  pure-Python scan over the extract.
- **Keep the `yr`/`tax_year` scan in Python**: rejected because it would force
  a second full read of `real_acct.txt` on every validation for a check the Rust
  line splitter already has in memory.

## Consequences

- Stored validation evidence changes under the ADR-0024 release rule: merge only
  when no Harris candidate is awaiting review or approved, and re-prepare held
  candidates afterwards.
- Python keeps only source- and file-level checks: required members, archive
  integrity and acquired-year checks, single fixtures file per source,
  `required source contains no records`, and `no row matches the header layout`.
- `FixturesAggregator` room-count conflict tracking in Python (`fixture_units`,
  `conflicting_fixtures`) is removed; `FixturesTable` remains the single owner
  of room-count parsing and conflict detection.
