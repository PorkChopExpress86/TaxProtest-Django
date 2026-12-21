#!/usr/bin/env bash
# Focused behavior checks for scripts/dc: the pytest database name it chooses, the dev
# image it names for the checkout's image inputs, and the commands it expands. Runs with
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
# The fake docker prints the pytest database name, logs every call with the image
# scripts/dc exported to FAKE_LOG, and reports an image present unless FAKE_NO_IMAGE is set.
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
echo "image=${TAXPROTEST_DEV_IMAGE:-} $*" >>"${FAKE_LOG:-/dev/null}"
if [ "${1:-}" = "image" ] && [ "${2:-}" = "inspect" ]; then
    [ -z "${FAKE_NO_IMAGE:-}" ]
    exit
fi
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
    mkdir -p "$checkout/crates/hcad_fast/src" "$checkout/crates/hcad_fast/target" "$checkout/counties"
    echo "FROM python" >"$checkout/Dockerfile"
    echo "django" >"$checkout/requirements.txt"
    echo "fn main() {}" >"$checkout/crates/hcad_fast/src/lib.rs"
}

# Print the dev image scripts/dc in checkout $1 runs a command with.
run_image() {
    local log="$TEST_ROOT/image.log"
    : >"$log"
    FAKE_LOG="$log" PATH="$TEST_ROOT/bin:$PATH" bash "$1/scripts/dc" ruff check . >/dev/null
    grep ' compose .* run ' "$log" | sed 's/^image=\([^ ]*\) .*/\1/'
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

# The dev image follows the image inputs and nothing else.
image_checkout="$TEST_ROOT/images/checkout"
make_checkout "$image_checkout"
image="$(run_image "$image_checkout")"
[[ "$image" == taxprotest-django-taxprotest-dev:inputs-* ]] || fail "unexpected dev image '$image'"
[ "$(run_image "$image_checkout")" = "$image" ] || fail "the dev image changed between two runs"
echo "print('app code')" >"$image_checkout/counties/app.py"
echo "build output" >"$image_checkout/crates/hcad_fast/target/out.o"
[ "$(run_image "$image_checkout")" = "$image" ] ||
    fail "app code or crate build output changed the dev image"
echo "fn main() { changed() }" >"$image_checkout/crates/hcad_fast/src/lib.rs"
crate_image="$(run_image "$image_checkout")"
[ "$crate_image" != "$image" ] || fail "a crate change kept the dev image '$image'"
[ "$(TAXPROTEST_DEV_IMAGE=custom:tag run_image "$image_checkout")" = "custom:tag" ] ||
    fail "TAXPROTEST_DEV_IMAGE did not override the dev image"

# A missing image is built before the run; a present one is not.
build_log="$TEST_ROOT/build.log"
: >"$build_log"
FAKE_NO_IMAGE=1 FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" \
    bash "$image_checkout/scripts/dc" ruff check . >/dev/null 2>&1
grep -q " compose .* build taxprotest-dev" "$build_log" || fail "a missing dev image was not built"
: >"$build_log"
FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" bash "$image_checkout/scripts/dc" ruff check . >/dev/null
if grep -q " build " "$build_log"; then fail "a present dev image was rebuilt"; fi

# guards runs the guard tests under pytest, with its own test database.
guards_log="$TEST_ROOT/guards.log"
: >"$guards_log"
guards_database="$(FAKE_LOG="$guards_log" PATH="$TEST_ROOT/bin:$PATH" bash "$image_checkout/scripts/dc" guards)"
assert_within_limit "$guards_database"
grep -q " run .* pytest -q counties/harris/tests/test_import_state_vocabulary.py" "$guards_log" ||
    fail "guards did not run the guard tests under pytest"

echo "scripts/dc checks passed"
