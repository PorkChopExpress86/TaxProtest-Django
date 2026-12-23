#!/usr/bin/env bash
# Focused behavior checks for the verify skill's verify.sh: `up` runs the image scripts/dc names for
# the checkout's image inputs, never the tag docker-compose.yml gives every checkout. Runs with Bash
# and fake docker and curl executables; it never contacts a Docker daemon.

set -euo pipefail

SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIRECTORY/../.." && pwd)"
SOURCE_SCRIPT="$ROOT/.claude/skills/verify/scripts/verify.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT
unset TAXPROTEST_DEV_IMAGE VERIFY_PORT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# The tag docker-compose.yml gives the dev image when nothing names another.
SHARED_IMAGE="$(sed -n 's/^ *image: \${TAXPROTEST_DEV_IMAGE:-\(.*\)}$/\1/p' "$ROOT/docker-compose.yml")"
[ -n "$SHARED_IMAGE" ] || fail "docker-compose.yml no longer names the dev image by TAXPROTEST_DEV_IMAGE"
export SHARED_IMAGE

# The fake docker keeps the images it built in FAKE_STATE/images, one per line, and appends every
# build to FAKE_STATE/builds. Like Compose, `build` builds the service's image and `up` builds one that
# is missing, then records in FAKE_STATE/up the image it runs. The fake server answers once an `up` ran.
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
image="${TAXPROTEST_DEV_IMAGE:-$SHARED_IMAGE}"
case " $* " in
    " image inspect "*) grep -qxF -- "$3" "$FAKE_STATE/images" ;;
    *" build "*) echo "$image" | tee -a "$FAKE_STATE/images" >>"$FAKE_STATE/builds" ;;
    *" ps "*) [ ! -e "$FAKE_STATE/up" ] || echo 0123456789abcdef ;;
    *" up "*)
        if ! grep -qxF -- "$image" "$FAKE_STATE/images"; then
            echo "$image" | tee -a "$FAKE_STATE/images" >>"$FAKE_STATE/builds"
        fi
        echo "$image" >"$FAKE_STATE/up"
        ;;
    *" down "*) rm -f "$FAKE_STATE/up" ;;
esac
FAKE
cat >"$TEST_ROOT/bin/curl" <<'FAKE'
#!/usr/bin/env bash
if [ -e "$FAKE_STATE/up" ]; then printf 200; else printf 000; fi
FAKE
chmod +x "$TEST_ROOT/bin/docker" "$TEST_ROOT/bin/curl"

export FAKE_STATE="$TEST_ROOT/state"
mkdir -p "$FAKE_STATE"

# Make a checkout at $1 with the image inputs scripts/dc names the image for.
make_checkout() {
    mkdir -p "$1/.claude/skills/verify/scripts" "$1/scripts" "$1/requirements"
    cp "$SOURCE_SCRIPT" "$1/.claude/skills/verify/scripts/verify.sh"
    cp "$ROOT/scripts/dc" "$1/scripts/dc"
    echo "FROM python" >"$1/Dockerfile"
    echo "django==5.2.20" >"$1/requirements/runtime.txt"
}

# Run verify.sh in checkout $1 and set `built` to the images it built.
verify() {
    local checkout="$1"
    shift
    : >"$FAKE_STATE/builds"
    PATH="$TEST_ROOT/bin:$PATH" bash "$checkout/.claude/skills/verify/scripts/verify.sh" "$@" >/dev/null ||
        fail "verify.sh $* failed"
    built="$(cat "$FAKE_STATE/builds")"
}

first="$TEST_ROOT/First-Checkout"
second="$TEST_ROOT/second-checkout"
third="$TEST_ROOT/third-checkout"
make_checkout "$first"
make_checkout "$second"
make_checkout "$third"
# Other checkouts already use the shared tag.
echo "$SHARED_IMAGE" >"$FAKE_STATE/images"

verify "$first" up
first_image="$built"
[[ "$first_image" == taxprotest-django-taxprotest-dev:inputs-* ]] || fail "the first up built '$built'"
running="$(cat "$FAKE_STATE/up")"
[ "$running" = "$first_image" ] || fail "the first up ran '$running', not '$first_image'"
verify "$first" up
[ -z "$built" ] || fail "a second up rebuilt '$built'"
verify "$first" down
[ -z "$built" ] || fail "down built '$built'"
verify "$first" up
[ -z "$built" ] || fail "an up after down rebuilt '$built'"
verify "$first" down

# Checkouts with the same image inputs share the image, and a changed lock gets one of its own.
verify "$second" up
[ -z "$built" ] || fail "a checkout with the same image inputs built '$built'"
verify "$second" down
echo "requests==2.34.2" >>"$second/requirements/runtime.txt"
verify "$second" up
[[ "$built" == taxprotest-django-taxprotest-dev:inputs-* && "$built" != "$first_image" ]] ||
    fail "a changed lock did not get its own image; up built '$built'"
verify "$second" down

export TAXPROTEST_DEV_IMAGE=custom:tag
verify "$third" up
[ "$built" = "custom:tag" ] || fail "TAXPROTEST_DEV_IMAGE did not name the image; up built '$built'"
verify "$third" up
[ -z "$built" ] || fail "a second up rebuilt the image TAXPROTEST_DEV_IMAGE names"

echo "verify.sh checks passed"
