#!/usr/bin/env bash
# Behavior checks for scripts/benchmark_etl_profiles.sh. Runs with Bash, Python and a fake docker executable;
# it never contacts a Docker daemon.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/tests/windows.sh
source "$ROOT/scripts/tests/windows.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "$TEST_ROOT/bin" "$TEST_ROOT/python-only" "$TEST_ROOT/no-python"
# The fake docker logs each stage it runs to FAKE_STATE/stages. A stage's container is there until it was
# measured, for a minute at most, or not at all with FAKE_QUICK. With FAKE_RUN_EXIT a stage fails before it has
# a container.
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
case "$*" in
    "container inspect "*) [ -e "$FAKE_STATE/$3" ] ;;
    "stats "*)
        echo "12.50%|512MiB / 2GiB"
        touch "$FAKE_STATE/measured-$2"
        ;;
    "compose run --name "*)
        echo "$4" >>"$FAKE_STATE/stages"
        echo "output of $4"
        if [ -n "${FAKE_RUN_EXIT:-}" ]; then exit "$FAKE_RUN_EXIT"; fi
        if [ -n "${FAKE_QUICK:-}" ]; then exit 0; fi
        touch "$FAKE_STATE/$4"
        for _ in {1..60}; do
            sleep 1
            if [ -e "$FAKE_STATE/measured-$4" ]; then break; fi
        done
        rm "$FAKE_STATE/$4"
        ;;
    *) exit 64 ;;
esac
FAKE
# As on Windows, where python3 can be a link to the Microsoft Store.
printf '#!/usr/bin/env bash\necho "Python was not found" >&2\nexit 49\n' | tee "$TEST_ROOT/python-only/python3" \
    "$TEST_ROOT/no-python/python3" >"$TEST_ROOT/no-python/python"
printf '#!/usr/bin/env bash\nexec "%s" "$@"\n' "$(command -v "$PYTHON")" >"$TEST_ROOT/python-only/python"
chmod +x "$TEST_ROOT"/*/*
export FAKE_STATE="$TEST_ROOT/state"
results="$TEST_ROOT/results"

# Run the benchmark with the fakes, and with the directory $1 before them; sets output, status and seconds.
benchmark() {
    rm -rf "$FAKE_STATE" "$results"
    mkdir "$FAKE_STATE"
    touch "$FAKE_STATE/stages"
    local start=$SECONDS
    status=0
    output="$(PATH="$1:$TEST_ROOT/bin:$PATH" timeout 250 bash "$ROOT/scripts/benchmark_etl_profiles.sh" \
        "$results" 2>&1)" || status=$?
    seconds=$((SECONDS - start))
}

# Both report files have the four stages in order, each with $1 measurements or more.
reported() {
    "$PYTHON" - "$results" "$1" <<'PY' || fail "the report is not the one of four stages: $output"
import json, pathlib, sys

results, least = pathlib.Path(sys.argv[1]), int(sys.argv[2])
stages = ["legacy_building", "legacy_gis", "modern_property_stage", "modern_gis_stage"]
rows = json.loads((results / "summary.json").read_text())
assert [row["stage"] for row in rows] == stages, rows
assert all(row["exit_code"] == 0 and row["samples"] >= least for row in rows), rows
if least:
    assert all((row["cpu_peak_percent"], row["mem_peak_mib"]) == (12.5, 512) for row in rows), rows
lines = (results / "report.md").read_text().splitlines()
assert [line.split(" | ")[0] for line in lines if "_" in line] == ["| " + stage for stage in stages], lines
PY
}

benchmark "$TEST_ROOT/bin"
[ "$status" -eq 0 ] || fail "four stages that passed exited $status: $output"
reported 1
for stage in legacy_building legacy_gis modern_property_stage modern_gis_stage; do
    grep -q "^output of bench_" "$results/$stage.log" || fail "the log of $stage lacks the stage's output"
    grep -qE "^real [0-9.,]+$" "$results/$stage.log" || fail "the log of $stage has no time"
done

# Nothing waits for a container that never comes: not after a command that failed, nor after a quick one.
FAKE_RUN_EXIT=17 benchmark "$TEST_ROOT/bin"
[ "$status" -eq 17 ] || fail "a stage that exited 17 gave $status: $output"
[ "$seconds" -lt 60 ] || fail "a stage that failed at once took $seconds seconds"
[[ "$output" == *"Stage legacy_building failed; see "* ]] || fail "the failed stage was not named: $output"
[ "$(wc -l <"$FAKE_STATE/stages")" -eq 1 ] || fail "the stages after a failed one ran"

FAKE_QUICK=1 benchmark "$TEST_ROOT/python-only"
[ "$status" -eq 0 ] || fail "with a python3 that does not run, the script exited $status: $output"
reported 0

# A missing Python is found before the first stage, not after the last.
FAKE_QUICK=1 benchmark "$TEST_ROOT/no-python"
[ "$status" -eq 1 ] || fail "without a Python the script exited $status: $output"
[[ "$output" == *"Install Python 3"* ]] || fail "a missing Python was not named: $output"
[ ! -s "$FAKE_STATE/stages" ] || fail "a stage ran without a Python for the report"

echo "All benchmark checks passed."
