# Harris property imports

`etl_pipeline run`, `import_all_data` and `import_building_data` load HCAD's property, building and
parcel files, and publish them as one dataset when they qualify. Their bugs show in what a **second**
import does to the published dataset. Prove a change with the sequence it affects, and compare it
with "Harris County Production Path" in `docs/guides/DATABASE.md`.

`scripts/harris-property-import.sh` stages synthetic zips for the seeded homes, runs the real
command and prints the state it left. The files pass the real completeness check, and nothing
contacts HCAD. Its sources stay inside the container.

## Sequence

Start from a new instance (`verify.sh down`, then `up`), without `seed-tax`: it makes a published
candidate that has no files.

This is what January looks like: last year is published, and HCAD has not posted the new year.

```bash
H=.claude/skills/verify/scripts/harris-property-import.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence harris-property-import)"
last=$(($(date +%Y) - 1))
{
  $H stage $last 410000 2300                       # year, subject's value, subject's living area
  ETL_DATA_YEAR=$last $H import import_all_data    # publishes last year
  $H import import_all_data                        # asks for this year and is refused
  $H stage $last 1 2400 building                   # a new building file only
  $H import etl_pipeline run --scope building-only # follows the published year
} 2>&1 | tee "$dir/transcript.txt"
```

The first import publishes value 410000 and living area 2300. The second exits 1, its first error
starts "This import is for", and the subject keeps both. The third publishes living area 2400 beside
value 410000, with last year as its requested year.

After each import, compare these lines with what the change promises:

- `exit`: the command's exit code.
- `log`: the command's whole output, in a file of its own. The helper prints it without the `[INFO]`
  lines.
- `subject`: the published value and living area of `HT0000000001`.
- `published`: the live candidate and its source year.
- `operation`, `warnings` and `errors`: the last Import operation, the year it asked for, its
  candidate's state and its stored messages. `ended` says whether it has an end time, and `writer`
  whether the county writer is free. An `apply`
  prepares no candidate, so it shows `candidate None`: read `published` instead.

To see the result as a user does, open `/similar/HT0000000001/`: it shows the living area.

## Variations

- **Stop before publishing:** after a published import, stage other values and run
  `$H import etl_pipeline run --prepare-only`. It exits 0 with its candidate `prepared`, and `subject`
  keeps the old values. `$H apply` applies the newest candidate, and `$H apply <start of its id>`
  another. `subject` then has the new values. To see a stale candidate refused, prepare two before
  applying. Apply the newest, then run `$H apply <start of the older id>`: it exits 1 with "Published
  baseline changed". To prove the admin pages instead, use
  [import admin](../features/import-admin.md).
- **Some of the files:** name them after the area: `property`, `building`, `gis`.
- **Another year:** give `stage` another year, and the import `ETL_DATA_YEAR` or `--year`.
- **Flags** pass straight through, such as `--dry-run` or `--skip-contract-validation`.
- **An interrupted import:** `$H interrupt ctrl-c etl_pipeline run --scope building-only` stops a real
  import with Ctrl-C while it holds the county writer. It exits 130, its operation is `failed` with
  "Interrupted (KeyboardInterrupt)", and `writer` is `Available`. With `lost`, its database session ends
  first: `writer` is `Recovery required`, and every import is refused until `$H recover`. With
  `recovered`, an operator has recovered the writer meanwhile: the operation keeps the recovery's error,
  and has two warnings. `lost` and `recovered` sometimes stop the import in the middle of a query. It
  then exits 1 with the error "server closed the connection unexpectedly", which `recovered` stores after
  the recovery's error, with one warning. Run it again, after `$H recover` for `lost`. After each,
  `subject` is unchanged, and the next import runs, after `lost` once the writer is recovered.
- **A session that ends at a chosen query:** `$H ends-before '<part of the query>' etl_pipeline run --scope
  building-only` ends the import's session just before its first query outside a transaction that contains
  the text. With `SELECT pg_advisory_lock(` or `INSERT INTO "data_importoperation"` it exits 1 with "server
  closed the connection unexpectedly" and stores no operation, so `operation` still shows the import before
  it, `writer` is `Available`, and the next import runs. With a query that runs while the import holds the
  county writer, `writer` is `Recovery required` until `$H recover`. An import that succeeds without
  running the query then exits 1 with "No session ended"; one that fails first shows only its own error.
- **A running import:** `python manage.py check_running_imports` through `verify.sh exec`, while
  another shell runs an import.
- **Fresh sources:** `reset` deletes the staged zips and the files kept for the published candidate.
  The published rows stay, so stage all three files and run a full import next: a building or GIS
  import fails without the kept files.

## Gotchas

- Staged zips count as placed by hand, so they have no recorded year. Only the rows of the property
  file show theirs: a building file of any year loads as the year the import asks for. Each import of
  a staged building or parcels file therefore stores the warning "the year of this file is not
  recorded", one for each of the two files.
- `import_building_data` gets `--skip-download`, which also skips extracting: it loads the building
  files that the last successful import extracted. After a new building zip is staged it is refused
  with "extracted content does not match the retained archive", which is correct. Load that zip with
  `etl_pipeline run --scope building-only`.
- Every full import warns that no assessment history is loaded. The seed has none.
