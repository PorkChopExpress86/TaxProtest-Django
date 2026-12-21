#!/usr/bin/env bash
# Focused behavior checks for the pytest database name scripts/dc chooses. Runs with
# Bash, git, and a fake docker executable; it never contacts a Docker daemon.

set -euo pipefail

SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_SCRIPT="$(cd "$SCRIPT_DIRECTORY/.." && pwd)/dc"
TEST_ROOT="$(mktemp -d)"
readonly POSTGRES_NAME_LIMIT=63
readonly DJANGO_TEST_PREFIX="test_"

cleanup() {
    rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
for argument in "$@"; do
    case "$argument" in
        DATABASE_URL=*) echo "${argument##*/}" ;;
    esac
done
FAKE
chmod +x "$TEST_ROOT/bin/docker"

# Make a standalone checkout at $1 holding a copy of scripts/dc.
make_checkout() {
    local checkout="$1"
    mkdir -p "$checkout/scripts"
    git -C "$checkout" init -q
    cp "$SOURCE_SCRIPT" "$checkout/scripts/dc"
}

# Print the database name scripts/dc in checkout $1 passes to a pytest run.
pytest_database() {
    PATH="$TEST_ROOT/bin:$PATH" bash "$1/scripts/dc" pytest -q
}

assert_within_limit() {
    local database="$1"
    local test_database="${DJANGO_TEST_PREFIX}${database}"
    [ -n "$database" ] || fail "scripts/dc set no pytest database"
    [ "${#test_database}" -le "$POSTGRES_NAME_LIMIT" ] ||
        fail "'$test_database' is ${#test_database} characters, over $POSTGRES_NAME_LIMIT"
    [[ "$database" =~ ^[a-z0-9_]+$ ]] || fail "'$database' is not a plain lowercase identifier"
}

long_name="issue-197-remove-optional-source-warning-and-a-much-longer-tail"
first="$TEST_ROOT/one/$long_name"
second="$TEST_ROOT/two/$long_name"
short="$TEST_ROOT/one/Short-Name"
make_checkout "$first"
make_checkout "$second"
make_checkout "$short"

first_run="$(pytest_database "$first")"
first_rerun="$(pytest_database "$first")"
second_run="$(pytest_database "$second")"
short_run="$(pytest_database "$short")"

for database in "$first_run" "$first_rerun" "$second_run" "$short_run"; do
    assert_within_limit "$database"
done

[[ "$first_run" == taxprotest_issue_197_remove_optional_* ]] ||
    fail "'$first_run' does not keep a readable checkout slug"
[[ "$short_run" == taxprotest_short_name_* ]] ||
    fail "'$short_run' does not keep the whole short checkout slug"
[ "$first_run" != "$first_rerun" ] || fail "two runs in one checkout share '$first_run'"
[ "${first_run%_*}" = "${first_rerun%_*}" ] ||
    fail "runs in one checkout differ before the pid: '$first_run' vs '$first_rerun'"
[ "${first_run%_*}" != "${second_run%_*}" ] ||
    fail "checkouts at different paths share the name stem '${first_run%_*}'"

echo "scripts/dc database-name checks passed"
