# Brazoria property imports

`refresh_brazoria_annual` loads BCAD's certified roll and its parcel layer and publishes them as one
snapshot. `load_brazoria_cad` loads only the roll and publishes a Partial snapshot, whose homes have no
coordinates. `load_brazoria_gis` loads only the parcel layer and completes the published snapshot. Their
bugs show in what a **second** import does to the published snapshot, so prove a change with the sequence
it affects.

`scripts/brazoria-property-import.sh` stages synthetic zips for the seeded homes, runs the real command
and prints the state it left. Nothing contacts BCAD, and the files stay inside the container.

## Sequence

Start from a new instance (`verify.sh down`, then `up`).

```bash
B=.claude/skills/verify/scripts/brazoria-property-import.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence brazoria-property-import)"
{
  $B stage 2026 310000 2400                       # year, subject's assessed value, its living area
  $B import refresh_brazoria_annual --year 2026
  $B stage 2026 330000 2600
  $B import refresh_brazoria_annual --year 2026
  $B stage 2026 340000 2600 cad                   # a new roll only
  $B import load_brazoria_cad --year 2026
  $B import load_brazoria_gis --year 2026         # is held for a review
  $B apply                                        # approves it, then applies it
  $B reset
  $B import refresh_brazoria_annual --year 2026   # has no files
} 2>&1 | tee "$dir/transcript.txt"
```

| Step | `exit` | `subject`: value, living area | `published` | `operation` |
|---|---|---|---|---|
| first `refresh_brazoria_annual` | 0 | 310000.00, 2400.00, with coordinates | 2026, completed | annual published |
| second `refresh_brazoria_annual` | 0 | 330000.00, 2600.00, with coordinates | 2026, completed | annual published |
| `load_brazoria_cad` | 0 | 340000.00, 2600.00, no coordinates | 2026, partial | cad_recovery published |
| `load_brazoria_gis` | 0 | 340000.00, 2600.00, no coordinates | 2026, partial | gis_recovery awaiting_review |
| `apply` | – | 340000.00, 2600.00, with coordinates | 2026, completed | apply published |
| `refresh_brazoria_annual` after `reset` | 1 | 340000.00, 2600.00, with coordinates | 2026, completed | annual failed |

- The held import prints "awaiting_review; published data unchanged", and its `review` line gives
  `comparable: eligible comparison baseline unavailable` and the same for `report`: the Partial snapshot
  has no comparable homes to compare with.
- `apply` prints `awaiting_review`, then `review    approved`. It reviews and applies through the functions
  that the admin pages use. An `apply` prepares no candidate, so it shows `candidate None`.
- The last import fails with "No retained certified archive or extracted files were found for
  --skip-download."
- Each import that loads a roll stores two warnings about 6 `Plumbing` values: the staged value is a code
  that the importer leaves empty. So an imported home has no bathrooms.

To see the result as a user does, open `/brazoria/similar/000000010013/`. It shows the assessed value and 3
comparables. While the snapshot is Partial it shows neither, only "Coordinates with source provenance are
unavailable."

## Variations

- **Another candidate:** `$B apply <start of its id>`. Without an id, `apply` takes the newest one.
- **Some of the files:** name them after the area: `cad`, `gis`.
- **Flags** pass straight through, such as `--dry-run`.
- **The state alone:** `$B state`.

## Gotchas

- Pass `--year`. Without it `refresh_brazoria_annual` and `load_brazoria_cad` load the staged roll
  of the latest year, even when another year was staged after it.
- Look homes up by property ID. An import replaces the owners and addresses of the seed.
- `log` names a file with the command's whole output. The helper prints its last four lines.
- `stage` takes the homes and their places from `NEIGHBOURHOOD` in
  `counties/brazoria/tests/test_pages.py`, as the seed does. A home left out of the files would hold the
  import for a loss, and so would one outside the limits in `counties/brazoria/gis_coordinates.py`.
  `000000030002` never gets a parcel.
- `reset` also deletes the files kept for the published snapshot, so stage both files and run
  `refresh_brazoria_annual` next: a `load_brazoria_gis` can then not be applied.
