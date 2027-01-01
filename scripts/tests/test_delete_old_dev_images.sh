#!/usr/bin/env bash
# Behavior checks for .github/scripts/delete-old-dev-images. Runs with Bash, jq and a fake gh executable that
# answers from a file; it never contacts GitHub.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/.github/scripts/delete-old-dev-images"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
need_jq
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/gh" <<'FAKE'
#!/usr/bin/env bash
versions=users/some-owner/packages/container/taxprotest-dev/versions
case "$*" in
    "api --paginate $versions?per_page=100 --jq "*) [ -e "$VERSIONS" ] && jq -r "${!#}" "$VERSIONS" ;;
    "api --method DELETE $versions/"*) echo "${!###*/}" >>"$DELETED" ;;
    *) exit 1 ;;
esac
FAKE
chmod +x "$TEST_ROOT/bin/gh"
export VERSIONS="$TEST_ROOT/versions.json" DELETED="$TEST_ROOT/deleted"

# expect <exit code> <deleted ids> <id>:<age in hours>...
expect() {
    local wanted_code="$1" wanted="$2" version code=0
    shift 2
    : >"$DELETED"
    for version in "$@"; do
        jq -n --argjson id "${version%:*}" --argjson hours "${version#*:}" \
            '{id: $id, created_at: (now - $hours * 3600 | floor | todateiso8601)}'
    done | jq -s . >"$VERSIONS"
    [ "$#" -gt 0 ] || rm "$VERSIONS"
    PATH="$TEST_ROOT/bin:$PATH" GITHUB_REPOSITORY_OWNER=some-owner "$SCRIPT" >/dev/null 2>&1 || code=$?
    [ "$code" -eq "$wanted_code" ] || fail "versions '$*': exit $code"
    [ "$(tr -d '\r' <"$DELETED" | tr '\n' ' ')" = "$wanted" ] || fail "versions '$*': deleted $(cat "$DELETED")"
}

expect 0 "3 4 " 1:1 2:167 3:169 4:2000
expect 0 "" 1:1 2:100
expect 0 "" 3:169 4:2000
KEEP_DAYS=1 expect 0 "2 " 1:1 2:25
# Without an answer from GitHub.
expect 1 ""

echo "delete-old-dev-images checks passed"
