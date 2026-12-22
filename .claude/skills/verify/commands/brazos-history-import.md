# Brazos history import

`import_brazos_assessment_history` loads certified years into `AssessmentHistory` and records each
year's coverage. Most of its bugs show only across a **sequence** of imports, because an import can
start from the files an earlier one retained. Prove a change with the sequence it affects.

`scripts/history-import.sh` stages a synthetic archive for the seeded subject `BT0000000001`, runs
the real command and prints the state it left. Its sources stay inside the container.

## Sequence

Start without `verify.sh seed-history`: its rows and coverage would mix with what the import leaves.
If the instance has them, `verify.sh down` and `up` first.

```bash
H=.claude/skills/verify/scripts/history-import.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence history-import)"
{
  $H stage
  $H import
  $H import --skip-extract
} 2>&1 | tee "$dir/transcript.txt"
```

After each import, compare these lines with what the change promises:

- `exit`: the command's exit code.
- `rows` and `coverage`: the loaded values, and each year's status and failure category.
- `operation` and `warnings`: the last Import operation's stored status and warnings.
- `sources`: the files the operation recorded as its sources.
- `retained` and `reused`: the working copies it kept, and the operation it started from.
- `files`: every file left on disk.

The good archive loads one row, `('BT0000000001', 2025, Decimal('242613.00'))`, with coverage
`available`. To see it as a user does, open `/brazos/protest/BT0000000001/`: the 2025 history row
shows `$242,613`.

## Variations

- **Flags** pass straight through: `--dry-run`, `--skip-extract`, `--keep-extracted`, `--force`.
  Every import already gets `--skip-download`, so none contacts BCAD.
- **Failures:** `stage-bad-zip` (not a zip) and `stage-bad-data` (a zip with corrupt compressed
  data) replace the archive. Load the year first to prove what happens to a loaded year.
- **A replaced archive:** `stage-dated`, `import --keep-extracted`, then `stage-new-layout` (assessed
  value `200000.00`) or `stage-no-entity-file`, and import again. Do not `reset` in between: the
  files the first import kept are what the second must not load.
- **Another year:** `VERIFY_YEAR=2024 $H stage`, and the same variable on `import`.
- **Fresh sources:** `$H reset` deletes the staged archives and working copies. Rows stay; `verify.sh
  down` and `up` start from an empty database.

## Gotchas

- A newly staged archive is always the one the next import reads. The files already extracted still
  come from the copy the last import kept, if it kept one. `reused` shows which copies were used.
- After a `reset`, the next import warns that the earlier retained sources are unavailable and that
  it copied the base root. The recipe causes that warning, not the change.
