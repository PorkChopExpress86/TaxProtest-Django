#!/usr/bin/env bash
# Behavior checks for .github/scripts/dev-image, which gets CI's development image from the registry or builds
# it. Runs with Bash and a fake docker executable; it never contacts a registry.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/.github/scripts/dev-image"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir "$TEST_ROOT/bin"
# Writes each call, without the options, to a log. FAILS lists the commands that fail.
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
command="$1"
[ "$1" != compose ] || command="$2"
echo "$command ${!#} ${TAXPROTEST_DEV_IMAGE:-}" >>"$LOG"
[ "$command" != login ] || cat >"$LOG.password"
[[ " $FAILS " != *" $command "* ]]
FAKE
cat >"$TEST_ROOT/bin/date" <<'FAKE'
#!/usr/bin/env bash
[ "$*" = "-u +%F" ] && echo "$TODAY"
FAKE
chmod +x "$TEST_ROOT/bin/"*

INPUTS="$(printf 'a%.0s' {1..64})"
IMAGE="ghcr.io/some-owner/taxprotest-dev:2027-01-05-$INPUTS"
export LOG="$TEST_ROOT/log" TODAY=2027-01-05

# run <commands that fail> <argument>...: sets code, output, calls and the variables for later steps.
run() {
    : >"$LOG"
    : >"$TEST_ROOT/env"
    rm -f "$LOG.password"
    code=0
    output="$(FAILS="$1" PATH="$TEST_ROOT/bin:$PATH" GITHUB_ENV="$TEST_ROOT/env" GH_TOKEN=secret-token \
        GITHUB_ACTOR=someone GITHUB_REPOSITORY_OWNER=Some-Owner "$SCRIPT" "${@:2}" 2>&1)" || code=$?
    calls="$(cut -d ' ' -f 1 "$LOG" | tr '\n' ' ')"
}

run "" "$INPUTS"
[ "$code $calls" = "0 login pull " ] || fail "a stored image: exit $code after $calls"
grep -qxF "pull $IMAGE $IMAGE" "$LOG" || fail "it pulled another image: $(cat "$LOG")"
[ "$(cat "$TEST_ROOT/env")" = "TAXPROTEST_DEV_IMAGE=$IMAGE" ] || fail "later steps get: $(cat "$TEST_ROOT/env")"
[ "$(cat "$LOG.password")" = secret-token ] || fail "it logged in without the token"
[[ "$output" != *secret-token* ]] || fail "it printed the token"

run "" "$INPUTS" --store
[ "$code $calls" = "0 login pull " ] || fail "a stored image is stored again: exit $code after $calls"

run pull "$INPUTS"
[ "$code $calls" = "0 login pull build " ] || fail "no stored image: exit $code after $calls"
grep -qxF "build taxprotest-dev $IMAGE" "$LOG" || fail "it built under another name: $(cat "$LOG")"
[ "$(cat "$TEST_ROOT/env")" = "TAXPROTEST_DEV_IMAGE=$IMAGE" ] || fail "later steps do not get the built image"

run pull "$INPUTS" --store
[ "$code $calls" = "0 login pull build push " ] || fail "a new image is not stored: exit $code after $calls"
grep -qxF "push $IMAGE $IMAGE" "$LOG" || fail "it stored another image: $(cat "$LOG")"

# The registry only saves time, so no fault of it may fail CI.
run "login pull push" "$INPUTS" --store
[ "$code" -eq 0 ] && [[ "$calls" == *"build push "* ]] || fail "without the registry: exit $code after $calls"
[[ "$output" == *"::warning::"* ]] || fail "it does not say that the image was not stored: $output"

run "pull build" "$INPUTS" --store
[ "$code" -ne 0 ] || fail "it passed without an image"
[[ "$calls" != *push* ]] || fail "it stored an image that did not build"

# An image made on another day has older Debian packages.
TODAY=2027-01-06 run "" "$INPUTS"
grep -q "^pull .*:2027-01-06-$INPUTS " "$LOG" || fail "the next day it pulled: $(cat "$LOG")"

# hashFiles gives nothing when no file matches. Every checkout would then share one image.
for inputs in "" abc; do
    run "" "$inputs"
    [ "$code $calls" = "2 " ] || fail "inputs '$inputs': exit $code after $calls"
done

echo "dev-image checks passed"
