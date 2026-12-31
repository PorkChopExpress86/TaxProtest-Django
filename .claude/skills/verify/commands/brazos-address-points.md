# Brazos address-point enrichment

`enrich_brazos_address_points` finds a position for the homes that BCAD's parcel layer leaves out. With
`--apply` it writes to the published homes at once, without a review, so its faults show in what it writes
and in which state it refuses to.

`scripts/address-points.sh` takes the position of three seeded homes, runs the real command and prints the
state it left. The command asks two public services. Here the stand-ins of its own tests answer
(`counties/brazos/tests/fake_address_points.py`): the county's points know the first home, the US Census
geocoder the second, and neither knows the third.

## Sequence

```bash
P=.claude/skills/verify/scripts/address-points.sh
dir="$(.claude/skills/verify/scripts/verify.sh evidence brazos-address-points)"
{
  $P stage
  $P run
  $P run --apply --minimum-match-rate 0.9
  $P run --apply --minimum-match-rate 0.6
  $P stage-no-layer
  $P run --apply --minimum-match-rate 0
} 2>&1 | tee "$dir/transcript.txt"
```

1. The first run measures `match_rate=0.6667` and changes no home.
2. The second exits 1, because the rate is below the minimum, and changes no home.
3. The third places two homes: `BC0000000001` from `brazos-911-address-point` with the living area `2150.00`
   of the certified export, and `BC0000000002` from `us-census-geocoder` without one. `audits` has a row.
4. The last exits 1 with "parcel layer is not loaded", and changes no home. It is the state that
   `load_brazos_cad` leaves.

After each run, compare these lines with what the change promises:

- `exit`: the command's exit code. Its error is the `CommandError` line above it.
- `home`: position, source with its year, and living area of each of the three.
- `placed`: every home with a position from one of the two services.
- `operation`, `errors`, `measured` and `accuracy`: how the last Import operation ended, and the counts it
  stored.
- `audits`: year, outcome and number of placed homes of each audit row.

To see it as a user does, open `/brazos/similar/BC0000000001/` after `stage` and again after the third run.
First it says "Coordinates with source provenance are unavailable", then it lists matching homes.

## Variations

- **The accuracy of the points:** `$P run --check-accuracy` after `stage` compares four homes that have a parcel.
  `BC0000000006` is `exact` and 10 m from its point, `BC0000000007` is `no_street_type` and 2,000 m from it, and
  the other two have no point. It changes no home, and `accuracy` has the printed numbers. With `--apply` it is
  refused, and after `stage-no-layer` too.
- **Without the geocoder:** `$P run --skip-geocoder` after `stage` measures `match_rate=0.3333`, and with
  `--apply` it places `BC0000000001` alone. `VERIFY_DOWN=geocoder` beside it still exits 0, because the geocoder
  is not asked.
- **A service that fails:** `VERIFY_DOWN=points $P run` or `VERIFY_DOWN=geocoder $P run` exits 1 without a
  measurement.
- **Another year:** `VERIFY_YEAR=2024 $P run` is refused, because the seeded homes are of 2025.
- **Other addresses:** add them to `HOMES` and to the stand-ins in `scripts/address_points.py`.

## Gotchas

- `stage` starts the three homes again, but brings no position back that `stage-no-layer` took from the
  others. For that, run `verify.sh down` and `up`.
- The stand-ins show how the command treats an answer, not that the services still give it. For a change to
  a request or to how an answer is read, also run the command without `--apply` against the real services:
  `verify.sh exec python manage.py enrich_brazos_address_points --year 2025`, which takes some minutes.
