#!/usr/bin/env bash
# Behavior checks for the last job of .github/workflows/ci.yml, which branch protection requires: runs its
# command on what GitHub gives it for the jobs before it. taxprotest/tests/test_ci_workflow.py checks which jobs
# those are. Runs with Bash and jq.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
need_jq

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# The last step of the workflow, as GitHub runs it.
command="$(sed '1,/^      - name: Check that every job before this one succeeded$/d' "$ROOT/.github/workflows/ci.yml" |
    sed '1,/^        run: |$/d; s/^          //')"
[ -n "$command" ] || fail "ci.yml has no such step"

# Exit code of the step when the lookup ended as $1 and the other jobs as $2...
result() {
    local needs="{\"passed-run\": {\"result\": \"$1\", \"outputs\": {}}" number=0 job
    shift
    for job in "$@"; do
        number=$((number + 1))
        needs+=", \"job-$number\": {\"result\": \"$job\", \"outputs\": {}}"
    done
    code=0
    NEEDS="$needs}" bash -eo pipefail -c "$command" >/dev/null 2>&1 || code=$?
}

for lookup in skipped success failure; do
    result "$lookup" success success success
    [ "$code" -eq 0 ] || fail "every job succeeded, the lookup was '$lookup': exit $code"
done
for bad in failure cancelled skipped ""; do
    result skipped "$bad" success success
    [ "$code" -ne 0 ] || fail "it passed with a first job that was '$bad'"
    result skipped success success "$bad"
    [ "$code" -ne 0 ] || fail "it passed with a last job that was '$bad'"
done
result success
[ "$code" -ne 0 ] || fail "it passed without any job"

echo "CI result checks passed"
