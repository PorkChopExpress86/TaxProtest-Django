#!/usr/bin/env bash
# Behavior checks for scripts/setup.sh. Runs with only Bash and fake docker, python3, python and sleep; it
# starts no container, writes no .env and never waits.

set -euo pipefail

SETUP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/setup.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir "$TEST_ROOT/bin"
export PATH="$TEST_ROOT/bin:$PATH"

# "up" fails while FAKE_UP_FAILS is set. The first FAKE_FAILED_CHECKS migration checks fail. Like
# Docker, each exec takes what is on stdin.
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
echo "$*" >>"$CALLS"
case "$*" in
    "compose up -d --build") [ -z "${FAKE_UP_FAILS:-}" ] ;;
    "compose exec -T web python manage.py migrate --check")
        cat >/dev/null
        [ "$(grep -c -- '--check$' "$CALLS")" -gt "${FAKE_FAILED_CHECKS:-0}" ]
        ;;
    "compose exec web python manage.py createsuperuser") [ -z "${FAKE_SUPERUSER_FAILS:-}" ] ;;
    *)
        echo "unexpected fake docker invocation: $*" >&2
        exit 1
        ;;
esac
FAKE
# FAKE_NO_PYTHON3 is the Microsoft Store link of Windows, and FAKE_NO_PYTHON a computer without Python.
# With FAKE_PYTHON2, python is Python 2: only the version check fails.
cat >"$TEST_ROOT/bin/python3" <<'FAKE'
#!/usr/bin/env bash
name="$(basename "$0")"
[ "$name" = python ] || [ -z "${FAKE_NO_PYTHON3:-}" ] || exit 49
[ -z "${FAKE_NO_PYTHON:-}" ] || exit 49
[ -z "${FAKE_PYTHON2:-}" ] || [[ "$*" != *version_info* ]] || exit 1
[ "$1" != -c ] || exit 0
echo "$name $*" >>"$PYTHONS"
exit "${FAKE_ENV_STATUS:-0}"
FAKE
cp "$TEST_ROOT/bin/python3" "$TEST_ROOT/bin/python"
printf '#!/usr/bin/env bash\necho "$1" >>"$SLEEPS"\n' >"$TEST_ROOT/bin/sleep"
chmod +x "$TEST_ROOT"/bin/*

# Run the script with $1 as its input and the environment in the other arguments.
run_setup() {
    local input="$1"
    shift
    export CALLS="$TEST_ROOT/calls" SLEEPS="$TEST_ROOT/sleeps" PYTHONS="$TEST_ROOT/pythons"
    : >"$CALLS"
    : >"$SLEEPS"
    : >"$PYTHONS"
    CODE=0
    printf '%s' "$input" | env "$@" bash "$SETUP" >"$TEST_ROOT/out" 2>"$TEST_ROOT/err" || CODE=$?
}

expect_failure() {
    [ "$CODE" -eq 1 ] || fail "$1: expected exit 1, got $CODE"
    grep -Fq "$2" "$TEST_ROOT/err" || fail "$1: expected '$2' on stderr"
    ! grep -Fq "SETUP COMPLETE" "$TEST_ROOT/out" || fail "$1: says that the setup is complete"
}

expect_success() {
    [ "$CODE" -eq 0 ] || fail "$1: expected exit 0, got $CODE"
    local text
    for text in "SETUP COMPLETE!" "http://localhost:8020" \
        "only once the first Harris import has ended" "docker compose logs -f web" \
        'search finds no homes until a superuser approves and applies it: see "Data imports" in README.md' \
        'If that import failed, see "Import Issues" in docs/guides/SETUP.md'; do
        grep -Fq "$text" "$TEST_ROOT/out" || fail "$1: expected '$text'"
    done
}

checks() { grep -c -- '--check$' "$CALLS" || true; }

run_setup ""
expect_success "everything works"
[ "$(cat "$CALLS")" = "compose up -d --build
compose exec -T web python manage.py migrate --check" ] || fail "unexpected calls: $(cat "$CALLS")"
[ ! -s "$SLEEPS" ] || fail "waits although the migrations have run"
[ "$(cat "$PYTHONS")" = "python3 scripts/env_setup.py" ] || fail "unexpected Python: $(cat "$PYTHONS")"

run_setup "" FAKE_NO_PYTHON3=1
expect_success "Windows, where only python is Python"
[ "$(cat "$PYTHONS")" = "python scripts/env_setup.py" ] || fail "unexpected Python: $(cat "$PYTHONS")"

run_setup "" FAKE_NO_PYTHON3=1 FAKE_NO_PYTHON=1
expect_failure "no Python" "Neither python3 nor python runs Python 3"
[ ! -s "$CALLS" ] || fail "starts the containers without Python"

run_setup "" FAKE_NO_PYTHON3=1 FAKE_PYTHON2=1
expect_failure "only Python 2" "Neither python3 nor python runs Python 3"
[ ! -s "$PYTHONS" ] || fail "runs a script with Python 2"
[ ! -s "$CALLS" ] || fail "starts the containers with Python 2"

run_setup "" FAKE_ENV_STATUS=1
[ "$CODE" -eq 1 ] || fail "goes on without a .env"
[ ! -s "$CALLS" ] || fail "starts the containers without a .env"

run_setup "" FAKE_UP_FAILS=1
expect_failure "a failed start" "the containers did not start"
[ "$(checks)" -eq 0 ] || fail "asks for the migrations after a failed start"

run_setup "" FAKE_FAILED_CHECKS=2
expect_success "migrations that take a while"
[ "$(checks)" -eq 3 ] || fail "expected three checks, got $(checks)"
[ "$(wc -l <"$SLEEPS")" -eq 2 ] || fail "does not wait between the checks"

run_setup "" FAKE_FAILED_CHECKS=100000
expect_failure "migrations that never end" "docker compose logs web"
[ "$(checks)" -gt 3 ] || fail "gives the migrations no time"

# The only question is about the superuser, and the checks before it leave the answer alone.
run_setup "y" FAKE_FAILED_CHECKS=1
expect_success "a superuser"
grep -Fqx "compose exec web python manage.py createsuperuser" "$CALLS" || fail "makes no superuser"

run_setup "n"
expect_success "no superuser"
! grep -q createsuperuser "$CALLS" || fail "makes a superuser that nobody asked for"

run_setup "y" FAKE_SUPERUSER_FAILS=1
expect_success "a superuser that was not created"
grep -Fq "No superuser was created" "$TEST_ROOT/err" || fail "hides that no superuser was created"

echo "PASS: setup script behavior"
