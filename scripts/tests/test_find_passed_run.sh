#!/usr/bin/env bash
# Behavior checks for .github/scripts/find-passed-run, which lets CI on main skip its jobs.
# Runs with Bash, jq, and a fake gh executable that answers from files; it never contacts GitHub.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$ROOT/.github/scripts/find-passed-run"
WORKFLOW="$ROOT/.github/workflows/ci.yml"
# shellcheck source=scripts/tests/windows.sh
source "$ROOT/scripts/tests/windows.sh"
need_jq
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "$TEST_ROOT/bin"
# gh api <path> --jq <filter>: runs the real filter over runs.json or jobs-<run>.json.
cat >"$TEST_ROOT/bin/gh" <<'FAKE'
#!/usr/bin/env bash
echo "$2" >>"$FAKE_API/calls"
case "$2" in
    repos/owner/repo/actions/workflows/ci.yml/runs\?*) file=runs.json ;;
    repos/owner/repo/actions/runs/*/jobs\?*) file="${2#*/runs/}" file="jobs-${file%%/*}.json" ;;
    *) exit 1 ;;
esac
[ -e "$FAKE_API/$file" ] || { echo "gh: HTTP 502" >&2; exit 1; }
# The filter of the real one ends its lines as Linux does, and a jq for Windows does not.
set -o pipefail
jq -r "$4" "$FAKE_API/$file" | tr -d '\r'
FAKE
chmod +x "$TEST_ROOT/bin/gh"

readonly GATE="The gate"
readonly TREE=1111111111111111111111111111111111111111
readonly OTHER_TREE=2222222222222222222222222222222222222222
export FAKE_API="$TEST_ROOT/api"

# start_case <run id>:<tree> ...: the successful runs GitHub lists, newest first.
start_case() {
    rm -rf "$FAKE_API"
    mkdir "$FAKE_API"
    local run
    for run in "$@"; do
        jq -n --argjson id "${run%%:*}" --arg tree "${run#*:}" '{id: $id, head_commit: {tree_id: $tree}}'
    done | jq -s '{workflow_runs: .}' >"$FAKE_API/runs.json"
}

# jobs <run id> <gate conclusion> <other job's conclusion> ...
jobs() {
    local run="$1" gate="$2" conclusion
    shift 2
    {
        jq -n --arg name "$GATE" --arg conclusion "$gate" '{name: $name, conclusion: $conclusion}'
        for conclusion in "$@"; do
            jq -n --arg conclusion "$conclusion" '{name: "a job", conclusion: $conclusion}'
        done
    } | jq -s '{jobs: .}' >"$FAKE_API/jobs-$run.json"
}

# expect <run id or nothing> <case>: the script must print that and exit 0.
expect() {
    local status=0 output
    output="$(PATH="$TEST_ROOT/bin:$PATH" TZ=EST5 GITHUB_REPOSITORY=owner/repo GATE_JOB="$GATE" \
        bash "$SCRIPT" "${ARGUMENT-$TREE}" 2>/dev/null)" || status=$?
    [ "$status" = 0 ] || fail "$2: exited $status"
    [ "$output" = "$1" ] || fail "$2: printed '$output', expected '$1'"
}

start_case "7:$OTHER_TREE" "5:$TREE"
jobs 7 skipped success success
jobs 5 skipped success success
expect 5 "a run that passed on these files"
grep -q 'event=push&status=success&.*created=%3E%3D20..-..-..T..:..:..Z$' "$FAKE_API/calls" ||
    fail "the query does not ask for recent successful push runs: $(cat "$FAKE_API/calls")"
since="$(sed -n 's/.*created=%3E%3D//p' "$FAKE_API/calls")"
age=$(($(date +%s) - $(date -d "$since" +%s)))
((age >= 86400 && age < 86460)) || fail "the query reaches back $age seconds, not 24 hours"

start_case "7:$OTHER_TREE"
jobs 7 skipped success success
expect "" "only other files passed"

# The newest matching run reused an older one, which is the proof.
start_case "9:$TREE" "5:$TREE"
jobs 9 success skipped skipped
jobs 5 skipped success success
expect 5 "a run that reused another"
rm "$FAKE_API/jobs-9.json"
expect 5 "one run's jobs cannot be read"

start_case "9:$TREE"
jobs 9 success skipped skipped
expect "" "nothing but a run that reused another"
jobs 9 skipped success skipped
expect "" "a run that skipped one job"
jobs 9 success
expect "" "a run with no job but the gate"
echo "not json" >"$FAKE_API/jobs-9.json"
expect "" "an unreadable answer"

start_case
expect "" "no recent run"
rm "$FAKE_API/runs.json"
expect "" "GitHub does not answer"
start_case "5:null"
jobs 5 skipped success
ARGUMENT="" expect "" "no tree id"
ARGUMENT=null expect "" "a bad tree id"

# The lookup leaves out the calling job by name, so ci.yml must give it that job's name. With
# another name no run would ever count, and main would quietly go back to full runs.
gate="$(sed -n 's/^ *GATE_JOB: //p' "$WORKFLOW")"
grep -qxF "    name: $gate" "$WORKFLOW" || fail "GATE_JOB names no job in ci.yml: '$gate'"

echo "All find-passed-run checks passed."
