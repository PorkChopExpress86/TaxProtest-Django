# Harris jurisdiction import

`import_hcad_jur_exempt` loads HCAD's taxable values, exemptions and tax rates, which the Tax Impact
section of the protest report reads. Its bugs show in what a failed import leaves behind: the stored
rows must stay, and no file of the import may.

`scripts/harris-jurisdiction-import.sh` stages a synthetic zip for the seeded subject
`HT0000000001`, runs the real command and prints the state it left. Its sources stay inside the
container.

## Sequence

Start without `verify.sh seed-tax`: its rows would mix with what the import leaves.

```bash
J=.claude/skills/verify/scripts/harris-jurisdiction-import.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence harris-jurisdiction-import)"
{
  $J stage 400000 350000            # appraised value, taxable value
  $J import
  $J stage 410000 360000 damaged    # newer values, in a zip that cannot be read
  $J import
  $J stage 410000 360000
  $J import
} 2>&1 | tee "$dir/transcript.txt"
```

The first import stores two rows: the gross value `400000.00`, and the `RES` exemption of `50000.00`.
The second exits 1 with "Could not extract" and "File is not a zip file", and both rows stay. The third
stores `410000.00`.

After each import, compare these lines with what the change promises:

- `exit`: the command's exit code. Its error is the `CommandError` line above it.
- `rows`: account, taxing unit, exemption code, gross value and exemption of the year's stored rows.
- `rates`: the stored rate of each taxing unit, as a fraction.
- `operation`, `ended`, `warnings` and `errors`: how the last Import operation ended.
- `files`: every file left on disk. Only the staged zip belongs there.

## Variations

- **Other faults:** `missing` has no `jur_value.txt`, `utf-16` holds it saved as UTF-16, and `clash`
  holds a file and a folder of that name. Each exits 1, with an error that names the staged zip and never
  a folder under `.imports/`.
- **Flags** pass straight through: `--dry-run`, `--keep-extracted`, `--all-accounts`,
  `--rate-column prop`.
- **Another year:** `VERIFY_YEAR=2025 $J stage ...`, and the same variable on `import`.
- **Fresh sources:** `reset` deletes the staged zip. The rows stay.

## Gotchas

- The output of a UTF-16 file has NUL bytes, so `grep` calls it binary: use `grep -a`.
