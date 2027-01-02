#!/usr/bin/env bash
# Focused behavior checks for scripts/dc: the development Postgres it uses instead of the
# production stack, the pytest database name it chooses, the dev image it names for the
# checkout's image inputs, the commands it expands, the container it removes, and the one it
# starts for shell-tests. Runs with
# Bash, git, and a fake docker executable; it never contacts a Docker daemon.

set -euo pipefail

SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_SCRIPT="$(cd "$SCRIPT_DIRECTORY/.." && pwd)/dc"
# shellcheck source=scripts/tests/windows.sh
source "$SCRIPT_DIRECTORY/windows.sh"
TEST_ROOT="$(mktemp -d)"
readonly POSTGRES_NAME_LIMIT=63
readonly DJANGO_TEST_PREFIX="test_"
# What pytest-xdist adds for each worker of ``pytest -n``.
readonly WORKER_SUFFIX="_gw99"

cleanup() {
    rm -rf "$TEST_ROOT"
    # scripts/dc locks under /tmp; these are the two fake definitions' lock files.
    rm -f "/tmp/taxprotest-dc-0123456789ab-$(id -u).lock" "/tmp/taxprotest-dc-fedcba987654-$(id -u).lock"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "$TEST_ROOT/bin"
# The fake docker prints the pytest database name, logs every call with the image, MSYS_NO_PATHCONV
# and Postgres password scripts/dc exported to FAKE_LOG, and reports an image present unless
# FAKE_NO_IMAGE is set. It reports FAKE_POSTGRES_HASH as the hash of the postgres definition,
# and fails to start postgres when FAKE_POSTGRES_DOWN is set. A build prints a line on stdout and
# one on stderr, logs a Dockerfile that it reads from stdin, and exits with FAKE_BUILD_EXIT. A run
# exits with FAKE_RUN_EXIT, or lasts FAKE_RUN_SECONDS. With FAKE_TOOLS, it runs its command here, with the
# tools of that directory and the variables that the container would have.
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
echo "image=${TAXPROTEST_DEV_IMAGE:-} no_pathconv=${MSYS_NO_PATHCONV:-} password=${POSTGRES_PASSWORD:-} $*" >>"${FAKE_LOG:-/dev/null}"
case " $* " in
    *" config --hash postgres "*) echo "postgres ${FAKE_POSTGRES_HASH:-0123456789abcdef}"; exit ;;
    *" up "*) [ -z "${FAKE_POSTGRES_DOWN:-}" ] || { echo "postgres is unhealthy" >&2; exit 7; } ;;
    *" build "*)
        [ "${!#}" != - ] || sed 's/^/stdin: /' >>"${FAKE_LOG:-/dev/null}"
        echo "build step"
        echo "build error" >&2
        exit "${FAKE_BUILD_EXIT:-0}"
        ;;
esac
if [ "${1:-}" = "image" ] && [ "${2:-}" = "inspect" ]; then
    [ -z "${FAKE_NO_IMAGE:-}" ]
    exit
fi
for argument in "$@"; do
    case "$argument" in
        DATABASE_URL=*) echo "${argument##*/}" ;;
    esac
done
case " $* " in
    *" run "*)
        if [ -n "${FAKE_TOOLS:-}" ]; then
            export DATABASE_URL=development
            while [ "$1" != taxprotest-dev ]; do
                [ "$1" != -e ] || export "${2?}"
                shift
            done
            shift
            PATH="$FAKE_TOOLS:$PATH" exec "$@"
        fi
        [ -z "${FAKE_RUN_SECONDS:-}" ] || exec sleep "$FAKE_RUN_SECONDS"
        exit "${FAKE_RUN_EXIT:-0}"
        ;;
esac
FAKE
cat >"$TEST_ROOT/bin/flock" <<'FAKE'
#!/usr/bin/env bash
echo "flock $*" >>"${FAKE_LOG:-/dev/null}"
FAKE
chmod +x "$TEST_ROOT/bin/docker" "$TEST_ROOT/bin/flock"

# Make a standalone checkout at $1 holding a copy of scripts/dc.
make_checkout() {
    local checkout="$1"
    mkdir -p "$checkout/scripts"
    git -C "$checkout" init -q
    cp "$SOURCE_SCRIPT" "$checkout/scripts/dc"
    mkdir -p "$checkout/crates/hcad_fast/src" "$checkout/crates/hcad_fast/target" "$checkout/counties" \
        "$checkout/requirements"
    echo "FROM python" >"$checkout/Dockerfile"
    echo "django" >"$checkout/requirements/runtime.in"
    echo "django==5.2.20" >"$checkout/requirements/runtime.txt"
    echo "-r runtime.txt" >"$checkout/requirements/dev.in"
    echo "django==5.2.20" >"$checkout/requirements/dev.txt"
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
    local test_database="${DJANGO_TEST_PREFIX}${database}${WORKER_SUFFIX}"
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
# The slug is cut by the width of the rest, so a process id that gains a digit must not change it.
[[ "$first_run" =~ _[0-9]{6,}$ ]] || fail "the process id in '$first_run' has no fixed width"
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
# The image installs from the locks. The .in files only feed the lock command, which itself runs in
# the dev image, so editing one must not force a rebuild first.
echo "requests" | tee -a "$image_checkout/requirements/runtime.in" >>"$image_checkout/requirements/dev.in"
[ "$(run_image "$image_checkout")" = "$crate_image" ] || fail "an .in file changed the dev image"
locked_image="$crate_image"
for lock in runtime dev; do
    echo "requests==2.34.2" >>"$image_checkout/requirements/$lock.txt"
    new_image="$(run_image "$image_checkout")"
    [ "$new_image" != "$locked_image" ] || fail "a $lock.txt change kept the dev image '$locked_image'"
    locked_image="$new_image"
done
[ "$(TAXPROTEST_DEV_IMAGE=custom:tag run_image "$image_checkout")" = "custom:tag" ] ||
    fail "TAXPROTEST_DEV_IMAGE did not override the dev image"

# A missing image is built before the run; a present one is not.
build_log="$TEST_ROOT/build.log"
: >"$build_log"
FAKE_NO_IMAGE=1 FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" \
    bash "$image_checkout/scripts/dc" ruff check . >/dev/null 2>&1
grep -q " compose -p taxprotest-dc .* build taxprotest-dev" "$build_log" ||
    fail "a missing dev image was not built in the development project"
: >"$build_log"
FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" bash "$image_checkout/scripts/dc" ruff check . >/dev/null
if grep -q " build " "$build_log"; then fail "a present dev image was rebuilt"; fi

# A build that succeeds leaves only the line that announces it, so the end of the output is the
# command's own.
: >"$build_log"
build_shown="$(FAKE_NO_IMAGE=1 FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" \
    bash "$image_checkout/scripts/dc" ruff check . 2>&1)"
[ "$build_shown" = "scripts/dc: building $locked_image for this checkout's image inputs" ] ||
    fail "a build that succeeded showed: $build_shown"
grep -q " run .* ruff check \.$" "$build_log" || fail "the command did not run after the build"

# A build that fails shows its whole output on stderr, passes on its exit code and starts nothing.
: >"$build_log"
status=0
FAKE_NO_IMAGE=1 FAKE_BUILD_EXIT=17 FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" \
    bash "$image_checkout/scripts/dc" ruff check . >"$TEST_ROOT/build.out" 2>"$TEST_ROOT/build.err" ||
    status=$?
[ "$status" -eq 17 ] || fail "a build that exited 17 gave $status"
for line in "build step" "build error"; do
    grep -qx "$line" "$TEST_ROOT/build.err" || fail "a build that failed did not show '$line' on stderr"
done
[ ! -s "$TEST_ROOT/build.out" ] || fail "a build that failed wrote to stdout"
if grep -qE " (up|run) " "$build_log"; then fail "a build that failed started a container"; fi

# image prints the name every other command runs with, builds it when missing, and starts nothing.
: >"$build_log"
[ "$(FAKE_NO_IMAGE=1 FAKE_LOG="$build_log" PATH="$TEST_ROOT/bin:$PATH" \
    bash "$image_checkout/scripts/dc" image 2>/dev/null)" = "$(run_image "$image_checkout")" ] ||
    fail "image did not print the dev image alone"
grep -q " build taxprotest-dev" "$build_log" || fail "image did not build a missing dev image"
if grep -qE " (up|run) " "$build_log"; then fail "image started a container"; fi

# guards runs the guard tests under pytest, with its own test database.
guards_log="$TEST_ROOT/guards.log"
: >"$guards_log"
guards_database="$(FAKE_LOG="$guards_log" PATH="$TEST_ROOT/bin:$PATH" bash "$image_checkout/scripts/dc" guards)"
assert_within_limit "$guards_database"
grep -q " run .* pytest -q counties/harris/tests/test_import_state_vocabulary.py" "$guards_log" ||
    fail "guards did not run the guard tests under pytest"

# gates runs fmt, guards and check in one container, and its last line says which of them failed.
# Each fake tool logs its call and its database, and prints a line on stderr. It fails when FAKE_FAIL, a
# regular expression, matches the call. With FAKE_HANG it writes its process id there and hangs.
mkdir "$TEST_ROOT/tools"
cat >"$TEST_ROOT/tools/ruff" <<'FAKE'
#!/usr/bin/env bash
call="$(basename "$0") $*"
echo "$call database=$DATABASE_URL" >>"$FAKE_TOOL_LOG"
echo "$call on stderr" >&2
if [ -n "${FAKE_HANG:-}" ]; then
    echo "$$" >"$FAKE_HANG"
    exec sleep 60
fi
[ -z "${FAKE_FAIL:-}" ] || ! [[ "$call" =~ $FAKE_FAIL ]]
FAKE
chmod +x "$TEST_ROOT/tools/ruff"
for tool in black mypy pytest python; do cp "$TEST_ROOT/tools/ruff" "$TEST_ROOT/tools/$tool"; done
tool_log="$TEST_ROOT/tools.log"
gates_log="$TEST_ROOT/gates.log"
# Run mode $1 of scripts/dc with the fake tools. Its output goes to gates.out and gates.err, its exit code to $status.
run_gates() {
    : >"$tool_log"
    : >"$gates_log"
    status=0
    FAKE_TOOLS="$TEST_ROOT/tools" FAKE_TOOL_LOG="$tool_log" FAKE_LOG="$gates_log" PATH="$TEST_ROOT/bin:$PATH" \
        bash "$image_checkout/scripts/dc" "$1" >"$TEST_ROOT/gates.out" 2>"$TEST_ROOT/gates.err" || status=$?
}
# The calls of the tools, without the process id in the name of the test database.
tool_calls() { sed -E 's/_[0-9]+$//' "$tool_log"; }
expect_result() {
    [ "$status" -eq "$1" ] || fail "gates with FAKE_FAIL='${FAKE_FAIL:-}' exited $status, not $1"
    [ "$(tail -1 "$TEST_ROOT/gates.out")" = "scripts/dc gates: $2" ] ||
        fail "gates with FAKE_FAIL='${FAKE_FAIL:-}' did not end with '$2': $(cat "$TEST_ROOT/gates.out")"
}

expected=""
for mode in fmt guards check; do
    run_gates "$mode"
    [ "$status" -eq 0 ] || fail "$mode with tools that pass exited $status: $(cat "$TEST_ROOT/gates.err")"
    expected+="$(tool_calls)"$'\n'
done
run_gates gates
expect_result 0 "passed: fmt, guards, check"
[ "$(tool_calls)"$'\n' = "$expected" ] ||
    fail "gates did not run the commands of fmt, guards and check in that order: $(cat "$tool_log")"
[ "$(grep -c " run " "$gates_log")" -eq 1 ] || fail "gates did not start exactly one container: $(cat "$gates_log")"
gates_database="$(sed -n 's/^pytest .* database=.*\///p' "$tool_log")"
assert_within_limit "$gates_database"
if grep -v "^pytest " "$tool_log" | grep -qv " database=development$"; then
    fail "gates changed the database of another tool than pytest: $(cat "$tool_log")"
fi
# Docker carries stdout and stderr apart, so only what the container joins is sure to come before the result.
[ ! -s "$TEST_ROOT/gates.err" ] || fail "gates left the stderr of its tools apart: $(cat "$TEST_ROOT/gates.err")"
for name in fmt guards check; do
    grep -qx "scripts/dc gates: running $name" "$TEST_ROOT/gates.out" || fail "gates did not name $name as it ran"
done

all_calls="$(wc -l <"$tool_log")"
for case in "--select E501=fmt" "^pytest=guards" "^mypy=check" "^(pytest|mypy)=guards, check" \
    "--select E501|^pytest|^mypy=fmt, guards, check"; do
    FAKE_FAIL="${case%=*}" run_gates gates
    FAKE_FAIL="${case%=*}" expect_result 1 "FAILED: ${case##*=}"
    [ "$(wc -l <"$tool_log")" -eq "$all_calls" ] || fail "gates left out a tool after '${case%=*}' failed"
done
# fmt stops at its first command that fails, and the other two still run.
FAKE_FAIL="--fix" run_gates gates
FAKE_FAIL="--fix" expect_result 1 "FAILED: fmt"
if grep -q "^black \. " "$tool_log"; then fail "gates went on with fmt after its first command failed"; fi
[ "$(wc -l <"$tool_log")" -eq "$((all_calls - 2))" ] || fail "gates left out a tool after the start of fmt failed"

# A run that is stopped prints no result.
rm -f "$TEST_ROOT/hang.pid"
: >"$gates_log"
FAKE_HANG="$TEST_ROOT/hang.pid" FAKE_TOOLS="$TEST_ROOT/tools" FAKE_TOOL_LOG="$tool_log" FAKE_LOG="$gates_log" \
    PATH="$TEST_ROOT/bin:$PATH" bash "$image_checkout/scripts/dc" gates >"$TEST_ROOT/gates.out" 2>&1 &
interrupted=$!
for _ in $(seq 300); do
    if [ -s "$TEST_ROOT/hang.pid" ]; then break; fi
    sleep 0.1
done
kill -TERM "$interrupted"
status=0
wait "$interrupted" || status=$?
kill "$(cat "$TEST_ROOT/hang.pid")" || fail "gates never started its first tool"
[ "$status" -eq 143 ] || fail "gates stopped by SIGTERM gave $status"
grep -qx "scripts/dc gates: running fmt" "$TEST_ROOT/gates.out" || fail "gates was stopped before it began"
if grep -qE "passed|FAILED" "$TEST_ROOT/gates.out"; then fail "gates gave a result after SIGTERM"; fi
container="$(sed -n 's/^.* run --name \([^ ]*\) .*/\1/p' "$gates_log")"
tail -1 "$gates_log" | grep -q " rm -f $container$" || fail "a stopped gates left '$container' behind"

# Every command runs in the development project, from a main checkout and from a worktree.
# The main checkout has the production stack's directory name and .env.
production="$TEST_ROOT/production/TaxProtest-Django"
make_checkout "$production"
echo "POSTGRES_PASSWORD=production-secret" >"$production/.env"
git -C "$production" add Dockerfile requirements crates scripts
git -C "$production" -c user.name=test -c user.email=test@example.com commit -qm base
worktree="$TEST_ROOT/worktrees/ticket"
git -C "$production" worktree add -q --detach "$worktree"

compose_project() {
    grep -v " config --hash postgres$" "$1" | sed -n 's/^.* compose -p \([^ ]*\) .*/\1/p' | sort -u
}

dc_log="$TEST_ROOT/dc.log"
run_dc() {
    local checkout="$1"
    shift
    : >"$dc_log"
    FAKE_LOG="$dc_log" PATH="$TEST_ROOT/bin:$PATH" bash "$checkout/scripts/dc" "$@" >/dev/null
}

project=""
for checkout in "$production" "$worktree"; do
    for command in "pytest -q" "guards" "check" "fmt" "gates" "python manage.py shell"; do
        # shellcheck disable=SC2086
        run_dc "$checkout" $command
        where="'$command' from $(basename "$checkout")"
        if grep " compose " "$dc_log" | grep -qv " compose -p taxprotest-dc"; then
            fail "$where ran Compose outside the development project: $(cat "$dc_log")"
        fi
        if grep " compose " "$dc_log" | grep -qv " -f $(as_git_prints "$checkout")/docker-compose.dc.yml "; then
            fail "$where left out the overlay that renames the postgres container"
        fi
        if grep " compose " "$dc_log" | grep -qv " password=dc-only "; then
            fail "$where did not fix the throwaway credentials, so Compose would read .env"
        fi
        if grep -E " (up|run) " "$dc_log" | grep -qv " --progress quiet "; then
            fail "$where prints each container's state"
        fi
        grep " run " "$dc_log" | grep -q " --no-deps " || fail "$where lets Compose recreate postgres"
        grep -q " up .*--wait .*--no-recreate .*postgres$" "$dc_log" || fail "$where did not start postgres safely"
        grep -B1 " up " "$dc_log" | head -1 | grep -q "^flock " || fail "$where started postgres unlocked"
        started="$(grep -n " up " "$dc_log" | head -1 | cut -d: -f1)"
        ran="$(grep -n " run " "$dc_log" | head -1 | cut -d: -f1)"
        [ "$started" -lt "$ran" ] || fail "$where ran before postgres was up"
        project="${project:-$(compose_project "$dc_log")}"
        [ "$(compose_project "$dc_log")" = "$project" ] || fail "$where used another development Postgres"
    done
done

# The overlay drops what would tie the development Postgres to the main stack.
overlay="$SCRIPT_DIRECTORY/../../docker-compose.dc.yml"
grep -q "container_name: !reset null" "$overlay" || fail "the overlay keeps the main container name"
grep -q "ports: !reset \[\]" "$overlay" || fail "the overlay publishes the main stack's port"

# The overlay's command replaces the main stack's, so it repeats every setting of that one.
main_command="$(grep -m1 'command: \["postgres"' "$SCRIPT_DIRECTORY/../../docker-compose.yml" || true)"
main_command="${main_command%]}"
[ -n "$main_command" ] || fail "docker-compose.yml has no postgres command to compare"
grep -qF -- "$main_command, " "$overlay" || fail "the overlay's postgres command lacks '$main_command'"

# The run's container has a name of its own, is removed after the run, and passes on its exit code.
status=0
FAKE_RUN_EXIT=3 run_dc "$worktree" pytest -q || status=$?
[ "$status" -eq 3 ] || fail "a run that exited 3 gave $status"
container="$(sed -n 's/^.* run --name \([^ ]*\) .*/\1/p' "$dc_log")"
[[ "$container" == "$project-run-"* ]] || fail "unexpected run container '$container'"
tail -1 "$dc_log" | grep -q " rm -f $container$" || fail "'$container' was not removed after the run"

# An interrupted run stops at once and removes its container, even when only scripts/dc gets the
# signal. Wait for the container to start first, however slow this machine is.
mkdir -p "$worktree/scripts/tests"
touch "$worktree/scripts/tests/"{Dockerfile,test_one.sh}
for command in "pytest -q" shell-tests; do
    : >"$dc_log"
    # shellcheck disable=SC2086
    FAKE_RUN_SECONDS=60 FAKE_LOG="$dc_log" PATH="$TEST_ROOT/bin:$PATH" \
        bash "$worktree/scripts/dc" $command >/dev/null 2>&1 &
    interrupted=$!
    for _ in $(seq 300); do
        if grep -q " run .*--name " "$dc_log"; then break; fi
        sleep 0.1
    done
    SECONDS=0
    kill -TERM "$interrupted"
    status=0
    wait "$interrupted" || status=$?
    [ "$status" -eq 143 ] || fail "'$command' stopped by SIGTERM gave $status"
    [ "$SECONDS" -lt 30 ] || fail "an interrupted '$command' went on until its command ended"
    container="$(sed -n 's/^.* run .*--name \([^ ]*\) .*/\1/p' "$dc_log")"
    [ -n "$container" ] || fail "the interrupted '$command' never started its container"
    tail -1 "$dc_log" | grep -q " rm -f $container$" || fail "an interrupted '$command' left '$container' behind"
done

# A changed postgres definition gets a Postgres of its own; the old one is left alone.
FAKE_POSTGRES_HASH=fedcba9876543210 run_dc "$worktree" pytest -q
[ "$(compose_project "$dc_log")" != "$project" ] || fail "a changed postgres definition kept '$project'"
if grep -q " $project " "$dc_log"; then fail "a changed postgres definition touched '$project'"; fi

# Extracted HCAD sources are mounted only when asked for, and read-only.
TAXPROTEST_HCAD_EXTRACT=/data/hcad run_dc "$worktree" python -
grep -q " run .*-v $(as_git_prints /data/hcad):/hcad:ro .*taxprotest-dev python -$" "$dc_log" ||
    fail "TAXPROTEST_HCAD_EXTRACT was not mounted read-only"
# The files that an import kept are mounted the same way.
TAXPROTEST_IMPORT_SOURCES=/data/kept run_dc "$worktree" python measure.py
grep -q " run .*-v $(as_git_prints /data/kept):/sources:ro .*taxprotest-dev python measure.py$" "$dc_log" ||
    fail "TAXPROTEST_IMPORT_SOURCES was not mounted read-only"
# Docker takes a bare name for a volume and mounts an empty one, without an error. So a relative path becomes an
# absolute one. The folder does not have to exist.
mounted_from() {
    local folder="$1" path="$2" expected="$3" target source
    (cd "$folder" && TAXPROTEST_HCAD_EXTRACT="$path" TAXPROTEST_IMPORT_SOURCES="$path" run_dc "$worktree" ls)
    for target in hcad sources; do
        source="$(sed -n "s|^.* run .*-v \([^ ]*\):/$target:ro .*|\1|p" "$dc_log")"
        [[ "$source" = /* || "$source" = [A-Z]:/* ]] || fail "$path was mounted at /$target as '$source'"
        # Without following a link (-s), because Docker does not follow one before a .. either.
        [ "$(realpath -ms "$source")" = "$(realpath -ms "$(as_git_prints "$expected")")" ] ||
            fail "$path in $folder was mounted at /$target as '$source'"
    done
}
mkdir -p "$TEST_ROOT/data/below"
for path in kept ./kept below/kept; do mounted_from "$TEST_ROOT/data" "$path" "$TEST_ROOT/data/$path"; done
mounted_from "$TEST_ROOT/data/below" ../kept "$TEST_ROOT/data/kept"
# In a folder that was entered through a link, `ls ../kept` lists the one beside the real folder.
if symlink "$TEST_ROOT/data/below" "$TEST_ROOT/linked" "a mount from a folder behind a link"; then
    mounted_from "$TEST_ROOT/linked" ../kept "$TEST_ROOT/data/kept"
fi

# Git Bash on Windows rewrites /app/x for a Windows program such as docker, unless MSYS_NO_PATHCONV is set. Then
# it leaves the host's paths alone too, so scripts/dc converts those with cygpath. Here cygpath is a fake, and the
# fake docker, a script, gets its arguments as they are on Windows too.
mkdir "$TEST_ROOT/windows"
printf '#!/usr/bin/env bash\n[ "$#" = 2 ] && [ "$1" = -am ] && echo "W:${2#?:}"\n' >"$TEST_ROOT/windows/cygpath"
chmod +x "$TEST_ROOT/windows/cygpath"
database="$(pytest_database "$worktree")"
on_windows() { PATH="$TEST_ROOT/windows:$PATH" "$@"; }
TAXPROTEST_HCAD_EXTRACT=/data/hcad TAXPROTEST_IMPORT_SOURCES=C:/kept on_windows run_dc "$worktree" ls /app/x NAME=/tmp/x
files="-f W:$worktree/docker-compose.yml -f W:$worktree/docker-compose.dc.yml --project-directory W:$worktree"
if grep " compose " "$dc_log" | grep -qvF " no_pathconv=1 "; then fail "Git Bash would rewrite docker's arguments"; fi
if grep " compose " "$dc_log" | grep -qvF " $files "; then
    fail "docker did not get cygpath's paths of the checkout: $(cat "$dc_log")"
fi
grep -qE " run .* -v W:/data/hcad:/hcad:ro -v W:/kept:/sources:ro taxprotest-dev ls /app/x NAME=/tmp/x$" "$dc_log" ||
    fail "docker did not get cygpath's paths of the mounts, or another command: $(cat "$dc_log")"
on_windows pytest_database "$worktree" >"$TEST_ROOT/windows.out"
[ "$(sed 's/_[^_]*$//' "$TEST_ROOT/windows.out")" = "${database%_*}" ] ||
    fail "the form of the host's paths changed the test database: $(cat "$TEST_ROOT/windows.out")"

# shell-tests starts one container of its own image, with the checkout read-only and no network.
shell_log="$TEST_ROOT/shell.log"
spaced="$TEST_ROOT/one/with a space"
make_checkout "$spaced"
mkdir -p "$spaced/scripts/tests"
touch "$spaced/scripts/tests/"{test_one.sh,test_two.sh,test_three.mjs,windows.sh}
echo "FROM python" >"$spaced/scripts/tests/Dockerfile"
shell_tests() {
    : >"$shell_log"
    FAKE_LOG="$shell_log" PATH="$TEST_ROOT/bin:$PATH" bash "$spaced/scripts/dc" shell-tests "$@"
}
shell_image() { sed -n 's/^.* image inspect \([^ ]*\).*/\1/p' "$shell_log"; }

(cd / && shell_tests) >/dev/null
mounted="$(as_git_prints "$spaced")"
image="$(shell_image)"
[ -n "$image" ] || fail "shell-tests did not look for its image"
started="$(grep " run " "$shell_log")"
[[ "$started" == *" --network none "* ]] || fail "shell-tests gives the tests a network: $started"
[[ "$started" == *" -v $mounted:/src:ro "* ]] || fail "shell-tests did not mount the checkout read-only: $started"
[[ "$started" == *" $image bash /src/scripts/tests/run-in-container test_one.sh test_three.mjs test_two.sh" ]] ||
    fail "shell-tests without a name did not run every test in its image: $started"
if grep -qE " (compose|build) |taxprotest-django-taxprotest-dev" "$shell_log"; then
    fail "shell-tests used Compose, the development image or a new build: $(cat "$shell_log")"
fi
container="$(sed -n 's/^.* run .*--name \([^ ]*\) .*/\1/p' "$shell_log")"
# The filter that docs/guides/WORKTREES.md gives for the development runs.
[[ "$container" =~ taxprotest-dc-.*-run- ]] || fail "unexpected shell-tests container '$container'"
tail -1 "$shell_log" | grep -q " rm -f $container$" || fail "shell-tests left '$container' behind"

shell_tests test_two.sh scripts/tests/test_three.mjs >/dev/null ||
    fail "shell-tests refused the name of a test, or its path from the root"
grep -q " run .* test_two.sh test_three.mjs$" "$shell_log" || fail "shell-tests did not run the named tests only"
if grep -q " run .*test_one.sh" "$shell_log"; then fail "shell-tests ran a test that was not named"; fi
for name in test_four.sh windows.sh "test_one.sh test_two.sh" ""; do
    status=0
    shell_tests test_one.sh "$name" >/dev/null 2>"$TEST_ROOT/shell.err" || status=$?
    [ "$status" -eq 2 ] || fail "shell-tests with the unknown test '$name' exited $status"
    grep -q "test_three.mjs" "$TEST_ROOT/shell.err" || fail "shell-tests did not list the tests it knows"
    [ ! -s "$shell_log" ] || fail "shell-tests called docker for the unknown test '$name'"
done

status=0
FAKE_RUN_EXIT=1 shell_tests >/dev/null || status=$?
[ "$status" -eq 1 ] || fail "failed shell tests gave $status"

# The image is built once for each state of its Dockerfile.
FAKE_NO_IMAGE=1 shell_tests >/dev/null 2>&1
# deploy.sh removes unused images by this label.
grep -q " build --label com.docker.compose.service=taxprotest-dev -t $image " "$shell_log" ||
    fail "shell-tests did not build '$image' with the label: $(cat "$shell_log")"
grep -qx "stdin: FROM python" "$shell_log" || fail "the build of '$image' did not get its Dockerfile"
status=0
FAKE_NO_IMAGE=1 FAKE_BUILD_EXIT=9 shell_tests >/dev/null 2>"$TEST_ROOT/shell.err" || status=$?
[ "$status" -eq 9 ] || fail "a failed build of the shell-tests image gave $status"
grep -q "build step" "$TEST_ROOT/shell.err" && grep -q "build error" "$TEST_ROOT/shell.err" ||
    fail "shell-tests hid the output of a failed build"
if grep -q " run " "$shell_log"; then fail "shell-tests ran without its image"; fi
echo "RUN changed" >>"$spaced/scripts/tests/Dockerfile"
shell_tests >/dev/null
[ "$(shell_image)" != "$image" ] || fail "a changed Dockerfile kept the shell-tests image '$image'"

# Without a development Postgres nothing runs, and the failure reaches the caller.
if FAKE_POSTGRES_DOWN=1 run_dc "$production" pytest -q 2>"$TEST_ROOT/down.err"; then
    fail "pytest succeeded without a Postgres"
fi
grep -q "postgres is unhealthy" "$TEST_ROOT/down.err" || fail "Compose's error was hidden"
if grep -q " run " "$dc_log"; then fail "a command ran without a Postgres"; fi

echo "scripts/dc checks passed"
