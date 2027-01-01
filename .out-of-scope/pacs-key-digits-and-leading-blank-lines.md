# A raised digit in a PACS property key, and 1,000 blank lines at the start of a PACS file

The reader of the PACS format, `PacsReader` in `crates/hcad_fast/src/pacs.rs`, has two odd rules. The property
imports of Brazos and Brazoria both use it.

1. The check that a property key is 12 digits (`is_so_many_digits`) also accepts `¹`, `²` and `³`, as
   Python's `str.isdigit` does.
2. The record length is the commonest length of the first 1,000 lines (`commonest_length`). Blank lines are not
   measured, but they use up the 1,000. After 1,000 blank lines the length is 0, and the import refuses the
   file: "CAD preflight failed PACS record length for APPRAISAL_LAND_DETAIL.TXT, line 1001: 199 characters,
   but the file's records have 0." With 999 blank lines the file loads.

The assessment history has the second rule too, in `iter_pacs_records`. It refuses the year as
`entity_info_truncated` and, as for every refused file, removes the history rows that the year had.

## Why this is out of scope

No real file does either. On 2027-01-01 a scan read every row of the six files that the imports use, in the
certified exports of 2022 to 2026 of both counties. No key has one of the three characters, and none of the
files has a blank line among its first 1,000. [The earlier decision](brazos-negative-bedroom-count.md) had
already found this for the Brazos keys of three of those years.

**The raised digit** affects only the homes whose rows have it, but without a message:

- When a home has such a key in every file, it is stored under the wrong key and gets no coordinates, because
  the parcel layer has the right key. It is found in search, but cannot be compared. In Brazos,
  `enrich_brazos_address_points --apply` can place it by its address, and it can then be compared.
- If the home was published before, its right key disappears from the site. The import counts it as lost, but
  waits for a review only when more than 1% of the ready homes are lost. With 1 of 200 homes, the annual
  refresh of both counties published at once.
- When only one row has such a key, for example a land row, that row is stored without belonging to a home, and
  no message says so. With one of two `MAIN AREA` rows, the Brazoria home was published with 2,000 square feet
  instead of 2,500, which can also change its comparables.

**The blank lines** store nothing wrong. A property import refuses the file and leaves the published data as
it was. The history import leaves the year without rows until it is run again with a good file. The reason is
misleading, but it names line 1001, where the first record is.

Each fix is small, but it changes what an import accepts, in a reader that was written to change no rule, for
files that nobody has seen. Tests pin both rules, so they do not change by accident.

What would change this decision: an export that has such a key or starts with so many blank lines, or a change
to either rule that is needed for another reason.

## Prior requests

- #760: "Two odd rules of the PACS readers: a raised digit passes in a property key, and 1,000 leading blank
  lines refuse the file"
- #573: the raised digit in a Brazos key, decided in `brazos-negative-bedroom-count.md`
