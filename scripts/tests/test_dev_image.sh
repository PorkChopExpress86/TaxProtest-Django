#!/usr/bin/env bash
# Behavior checks for .github/scripts/dev-image, which gets CI's development image from the registry or builds
# it. Runs with Bash, a small git checkout and a fake docker executable; it never contacts a registry.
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
[[ " ${FAILS:-} " != *" $command "* ]]
FAKE
# HANGS lists the docker commands that never answer: the time limit ends them.
cat >"$TEST_ROOT/bin/timeout" <<'FAKE'
#!/usr/bin/env bash
[[ "$1" =~ ^[1-9][0-9]*$ ]] || exit 125
echo "$3" >>"$LOG.limited"
[[ " ${HANGS:-} " != *" $3 "* ]] || exit 124
"${@:2}"
FAKE
cat >"$TEST_ROOT/bin/date" <<'FAKE'
#!/usr/bin/env bash
[ "$*" = "-u +%F" ] && echo "$TODAY"
FAKE
chmod +x "$TEST_ROOT/bin/"*

repo="$TEST_ROOT/repo"
mkdir -p "$repo/requirements" "$repo/crates/hcad_fast/src"
for input in Dockerfile .dockerignore docker-compose.yml docker-compose.dc.yml requirements/runtime.txt \
    requirements/dev.txt Cargo.toml Cargo.lock crates/hcad_fast/src/rows.rs README.md; do
    echo "$input" >"$repo/$input"
done
git init -q "$repo"
git -C "$repo" config core.autocrlf false
git -C "$repo" add .

export LOG="$TEST_ROOT/log" TODAY=2027-01-05

# run <argument>...: sets code, output, calls, pulled and the variables for later steps.
run() {
    : >"$LOG"
    : >"$LOG.limited"
    : >"$TEST_ROOT/env"
    rm -f "$LOG.password"
    code=0
    output="$(cd "$repo" && PATH="$TEST_ROOT/bin:$PATH" GITHUB_ENV="$TEST_ROOT/env" GH_TOKEN=secret-token \
        GITHUB_ACTOR=someone GITHUB_REPOSITORY_OWNER=Some-Owner "$SCRIPT" "$@" 2>&1)" || code=$?
    calls="$(cut -d ' ' -f 1 "$LOG" | tr '\n' ' ')"
    pulled="$(sed -n 's/^pull \([^ ]*\) .*/\1/p' "$LOG")"
}

run
[ "$code $calls" = "0 login pull " ] || fail "a stored image: exit $code after $calls: $output"
IMAGE="$pulled"
[[ "$IMAGE" =~ ^ghcr\.io/some-owner/taxprotest-dev:2027-01-05-[0-9a-f]{64}$ ]] || fail "it pulled '$IMAGE'"
[ "$(cat "$TEST_ROOT/env")" = "TAXPROTEST_DEV_IMAGE=$IMAGE" ] || fail "later steps get: $(cat "$TEST_ROOT/env")"
[ "$(cat "$LOG.password")" = secret-token ] || fail "it logged in without the token"
[[ "$output" != *secret-token* ]] || fail "it printed the token"

run --store
[ "$code $calls" = "0 login pull " ] || fail "a stored image is stored again: exit $code after $calls"

FAILS=pull run
[ "$code $calls" = "0 login pull build " ] || fail "no stored image: exit $code after $calls"
grep -qxF "build taxprotest-dev $IMAGE" "$LOG" || fail "it built under another name: $(cat "$LOG")"
[ "$(cat "$TEST_ROOT/env")" = "TAXPROTEST_DEV_IMAGE=$IMAGE" ] || fail "later steps do not get the built image"

FAILS=pull run --store
[ "$code $calls" = "0 login pull build push " ] || fail "a new image is not stored: exit $code after $calls"
grep -qxF "push $IMAGE $IMAGE" "$LOG" || fail "it stored another image: $(cat "$LOG")"

# The registry only saves time, so no fault of it may fail CI.
FAILS="login pull push" run --store
[ "$code" -eq 0 ] && [[ "$calls" == *"build push "* ]] || fail "without the registry: exit $code after $calls"
[[ "$output" == *"::warning::"* ]] || fail "it does not say that the image was not stored: $output"
HANGS="login pull push" run --store
[ "$code $calls" = "0 build " ] || fail "a registry that does not answer: exit $code after $calls"
[ "$(tr '\n' ' ' <"$LOG.limited")" = "login pull push " ] || fail "time limits only on: $(cat "$LOG.limited")"

FAILS="pull build" run --store
[ "$code" -ne 0 ] || fail "it passed without an image"
[[ "$calls" != *push* ]] || fail "it stored an image that did not build"

# An image made on another day has older Debian packages.
TODAY=2027-01-06 run
[ "$pulled" = "${IMAGE/2027-01-05/2027-01-06}" ] || fail "the next day it pulled '$pulled'"

# expect_another <case>: the checkout, changed in that way, asks for an image of its own. Then undoes the change.
expect_another() {
    git -C "$repo" add --all
    run
    [ -n "$pulled" ] && [ "$pulled" != "$IMAGE" ] || fail "$1: it pulled '$pulled'"
    git -C "$repo" read-tree "$before"
    git -C "$repo" checkout-index --all --force
    git -C "$repo" clean -fdq
}
before="$(git -C "$repo" write-tree)"
echo more >>"$repo/requirements/dev.txt"
expect_another "a changed lock"
mv "$repo/crates/hcad_fast/src/rows.rs" "$repo/crates/hcad_fast/src/row_parsing.rs"
expect_another "a renamed crate file"
echo new >"$repo/crates/hcad_fast/src/new.rs"
expect_another "a new crate file"
echo more >>"$repo/README.md"
git -C "$repo" add --all
run
[ "$pulled" = "$IMAGE" ] || fail "a file that the build does not read changes the name"

# Without this, an input that moved would drop out of the name, and a later change to it could get an old image.
git -C "$repo" rm -rq --cached crates
run
[ "$code" -ne 0 ] && [ -z "$calls" ] || fail "without the crates: exit $code after $calls"

echo "dev-image checks passed"
