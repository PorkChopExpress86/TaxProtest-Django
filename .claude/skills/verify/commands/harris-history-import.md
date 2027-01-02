# Harris history import

`import_assessment_history` loads HCAD's property and hearing files into `AssessmentHistory`. Its
bugs show across a **sequence** of imports: what a second import does to the values the first one
stored. Prove a change with the sequence it affects, and compare it with the rules under
"Individual Stage Commands (Harris)" in `docs/guides/DATABASE.md`.

`scripts/harris-history-import.sh` stages synthetic zips for the seeded subject `HT0000000001`,
runs the real command and prints the state it left. Its sources stay inside the container.

## Sequence

Start without `verify.sh seed-history`: its rows would mix with what the import leaves. If the
instance has them, `verify.sh down` and `up` first.

```bash
H=.claude/skills/verify/scripts/harris-history-import.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence harris-history-import)"
{
  $H stage 100000 90000            # property value, hearing value
  $H import
  $H stage 110000 95000 damaged    # new property value, a hearing zip that cannot be read
  $H import
} 2>&1 | tee "$dir/transcript.txt"
```

The first import stores `('HT0000000001', Decimal('90000.00'), Decimal('100000.00'))`: account,
assessed value, market value. The second keeps that row and ends `completed_with_warnings`. A
`110000.00` there means that the property value replaced the hearing value.

After each import, compare these lines with what the change promises:

- `exit`: the command's exit code.
- `rows`: the year's stored rows.
- `operation`, `warnings` and `errors`: the last Import operation's stored status and messages.
- `sources`: the files the operation recorded as its sources.
- `reused`: the operation whose working copies it started from.
- `files`: every file left on disk.

To see the result as a user does, open `/protest/HT0000000001/`: the history table shows the
year's row.

## Variations

- **The hearing zip:** `stage <property> none` has no zip. A third argument spoils it: `subfolder`
  and `capitals` hold the file under another path or name, `missing` holds only another file, and
  `damaged` is not a zip.
- **Which value wins:** give the two values either way round, such as `stage 290000 320000`.
- **A year with no stored rows:** `forget` deletes the year's rows and keeps the files.
- **Flags** pass straight through: `--skip-extract`, `--keep-extracted`. Every import already gets
  `--skip-download`, so none contacts HCAD.
- **Another year:** `VERIFY_YEAR=2025 $H stage ...`, and the same variable on `import`.
- **Several years in one import:** stage each of them, then `$H import --start-year 2024`. A year in the range
  without staged files fails, and the others load. `VERIFY_YEAR=2025 $H state` shows the rows of another year.
- **Fresh sources:** `reset` deletes the staged zips and working copies. Rows stay; `verify.sh down`
  and `up` start from an empty database.

## Gotchas

- `--skip-extract` needs the files an earlier import extracted from the same zips, so run
  `import --keep-extracted` first. After a `stage` that changes a file's contents it refuses them,
  which is correct. A zip that is absent (`none`) is not checked, so the hearing file extracted
  earlier still loads.
- After a `reset`, the next import warns that the earlier retained sources are unavailable if the
  last import kept its extracted files (`--keep-extracted` or `--skip-extract`). The recipe causes
  that warning, not the change.
