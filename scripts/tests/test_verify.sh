#!/usr/bin/env bash
# Focused behavior checks for the verify skill's verify.sh: `up` runs the image scripts/dc names for
# the checkout's image inputs, never the tag docker-compose.yml gives every checkout, and each
# checkout's instance gets a port of its own. Runs with Bash and fake docker and curl executables; it
# never contacts a Docker daemon.
# Also the arguments that the skill's Harris history and jurisdiction recipes take.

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
# is missing, then records in FAKE_STATE/up the image it runs and in FAKE_STATE/ports/<project> its
# port. `up` fails for a port of another project, or one in FAKE_STATE/allocated. The fake server answers
# on the port of each project, and on the ones in FAKE_STATE/answering.
# `exec` only writes its environment variable for Git Bash and its arguments to FAKE_STATE/exec, one per line.
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
image="${TAXPROTEST_DEV_IMAGE:-$SHARED_IMAGE}"
project=""
[ "$1 ${2:-}" != "compose -p" ] || project="$FAKE_STATE/ports/$3"
case " $* " in
    *" exec "*) printf '%s\n' "MSYS_NO_PATHCONV=${MSYS_NO_PATHCONV:-}" "$@" >"$FAKE_STATE/exec" ;;
    " image inspect "*) grep -qxF -- "$3" "$FAKE_STATE/images" ;;
    *" build "*) echo "$image" | tee -a "$FAKE_STATE/images" >>"$FAKE_STATE/builds" ;;
    *" ps "*) [ ! -e "$project" ] || echo 0123456789abcdef ;;
    *" port "*) [ -e "$project" ] && echo "127.0.0.1:$(cat "$project")" ;;
    *" up "*)
        if ! grep -qxF -- "$image" "$FAKE_STATE/images"; then
            echo "$image" | tee -a "$FAKE_STATE/images" >>"$FAKE_STATE/builds"
        fi
        if [ -e "$FAKE_STATE/broken" ]; then echo "no space left on device" >&2; exit 1; fi
        rm -f "$project"
        if grep -qxsF -- "$VERIFY_PORT" "$FAKE_STATE/allocated" "$FAKE_STATE"/ports/*; then
            echo "Bind for 127.0.0.1:$VERIFY_PORT failed: port is already allocated" >&2
            exit 1
        fi
        echo "$VERIFY_PORT" >"$project"
        echo "$image" >"$FAKE_STATE/up"
        ;;
    *" down "*) rm -f "$FAKE_STATE/up" "$project" ;;
esac
FAKE
cat >"$TEST_ROOT/bin/curl" <<'FAKE'
#!/usr/bin/env bash
port="${!#}" port="${port#http://127.0.0.1:}" port="${port%%/*}"
if grep -qxsF -- "$port" "$FAKE_STATE/answering" "$FAKE_STATE"/ports/*; then printf 200; else printf 000; fi
FAKE
chmod +x "$TEST_ROOT/bin/docker" "$TEST_ROOT/bin/curl"

export FAKE_STATE="$TEST_ROOT/state"
mkdir -p "$FAKE_STATE/ports"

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
    PATH="$TEST_ROOT/bin:$PATH" bash "$checkout/.claude/skills/verify/scripts/verify.sh" "$@" >"$TEST_ROOT/output" 2>&1 ||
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

verify "$third" down
unset TAXPROTEST_DEV_IMAGE

# Git Bash on Windows rewrites /app/x and NAME=/tmp/x for a Windows program such as docker, unless
# MSYS_NO_PATHCONV is set. Then it leaves Compose's own paths alone too, so verify.sh converts those with
# cygpath. It rewrites nothing for the fake docker, which is a script: this sees the variable and the paths only.
mkdir "$TEST_ROOT/cygpath"
cat >"$TEST_ROOT/cygpath/cygpath" <<'FAKE'
#!/usr/bin/env bash
[ "$#" = 2 ] && [ "$1" = -m ] && echo "C:$2"
FAKE
chmod +x "$TEST_ROOT/cygpath/cygpath"
PATH="$TEST_ROOT/cygpath:$PATH" verify "$first" exec env NAME=/tmp/x ls -d /app/scripts
cat >"$TEST_ROOT/expected" <<EXPECTED
MSYS_NO_PATHCONV=1
compose
-p
tpverify-first-checkout
--project-directory
C:$first
-f
C:$first/docker-compose.yml
-f
C:$first/.claude/skills/verify/compose.verify.yml
--profile
devtools
exec
-T
taxprotest-dev
env
NAME=/tmp/x
ls
-d
/app/scripts
EXPECTED
diff "$TEST_ROOT/expected" "$FAKE_STATE/exec" || fail "exec gave docker other paths, or no MSYS_NO_PATHCONV=1"

# Each checkout's instance gets a free port, and every later command finds it without being told.
expect_url() {
    verify "$1" url
    [ "$(cat "$TEST_ROOT/output")" = "http://127.0.0.1:$2" ] || fail "$3: $(cat "$TEST_ROOT/output")"
}
verify "$first" up
grep -qxF "READY http://127.0.0.1:18020" "$TEST_ROOT/output" || fail "the first instance is not on 18020"
echo 18021 >"$FAKE_STATE/answering"  # another server
echo 18022 >"$FAKE_STATE/allocated"  # an instance that has the port and does not answer yet
verify "$second" up
grep -qxF "READY http://127.0.0.1:18023" "$TEST_ROOT/output" ||
    fail "the second instance took no free port: $(cat "$TEST_ROOT/output")"
expect_url "$second" 18023 "url does not name the second instance"
expect_url "$first" 18020 "url does not name the first instance"
if PATH="$TEST_ROOT/bin:$PATH" bash "$third/.claude/skills/verify/scripts/verify.sh" url \
    >"$TEST_ROOT/output" 2>/dev/null; then fail "url named an instance of another checkout"; fi
[ ! -s "$TEST_ROOT/output" ] || fail "url printed an address without an instance"
verify "$first" down
verify "$second" up
expect_url "$second" 18023 "a second up moved the instance"
verify "$second" down

# A port that the caller names is taken or refused, never replaced.
refused() {
    if PATH="$TEST_ROOT/bin:$PATH" bash "$first/.claude/skills/verify/scripts/verify.sh" up \
        >"$TEST_ROOT/output" 2>&1; then fail "up went on: $1"; fi
    grep -qF -- "$1" "$TEST_ROOT/output" || fail "expected '$1', got: $(cat "$TEST_ROOT/output")"
    [ ! -e "$FAKE_STATE/up" ] || fail "up started an instance: $1"
}
VERIFY_PORT=18021 refused "Port 18021 already answers"
VERIFY_PORT=18022 refused "port is already allocated"
VERIFY_PORT=18050 verify "$first" up
expect_url "$first" 18050 "url does not name the port that was asked for"
verify "$first" down

# Another failure of Compose is shown, and no other port is tried.
touch "$FAKE_STATE/broken"
refused "no space left on device"
[ "$(grep -c "no space left" "$TEST_ROOT/output")" = 1 ] || fail "up tried again after another failure"

# The Harris recipes take `stage` with each fault they document, or none, and refuse any other. Their real
# verify.sh would need an instance, so a stand-in beside them records what they ask it to run.
recipes="$TEST_ROOT/recipes"
mkdir "$recipes"
cp "$(dirname "$SOURCE_SCRIPT")"/harris-{history,jurisdiction}-import.sh "$recipes/"
cat >"$recipes/verify.sh" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "$@" >"$FAKE_STATE/recipe"
FAKE
chmod +x "$recipes/verify.sh"

stages() {
    local recipe="$1"
    shift
    rm -f "$FAKE_STATE/recipe"
    bash "$recipes/$recipe" stage "$@" >"$TEST_ROOT/output" 2>&1 ||
        fail "$recipe refused stage $*: $(head -1 "$TEST_ROOT/output")"
    grep -qxF -- "VERIFY_ARGS=stage $*" "$FAKE_STATE/recipe" || fail "$recipe did not pass on stage $*"
}
refuses() {
    local recipe="$1" status=0
    shift
    rm -f "$FAKE_STATE/recipe"
    bash "$recipes/$recipe" stage "$@" >"$TEST_ROOT/output" 2>&1 || status=$?
    [ "$status" = 2 ] || fail "$recipe stage $* exited $status, not 2"
    grep -qF -- "$recipe stage " "$TEST_ROOT/output" || fail "$recipe stage $* did not print the usage"
    [ ! -e "$FAKE_STATE/recipe" ] || fail "$recipe ran stage $*"
}
for fault in "" subfolder capitals missing damaged; do
    stages harris-history-import.sh 100000 90000 $fault
done
stages harris-history-import.sh 100000 none
refuses harris-history-import.sh 100000 90000 bogus
refuses harris-history-import.sh 100000 none damaged
refuses harris-history-import.sh 100000 90000 damaged extra
for fault in "" damaged missing utf-16 clash; do
    stages harris-jurisdiction-import.sh 400000 350000 $fault
done
refuses harris-jurisdiction-import.sh 400000 350000 bogus
refuses harris-jurisdiction-import.sh 400000 350000 damaged extra

# Linux accepts an empty alternative in a pattern and Git Bash refuses it, so only the text shows it there.
if grep -nE '=~.*(\(\||\|\))' "$(dirname "$SOURCE_SCRIPT")"/*.sh; then
    fail "a pattern above has an empty alternative, which Git Bash on Windows refuses"
fi

echo "verify.sh checks passed"
