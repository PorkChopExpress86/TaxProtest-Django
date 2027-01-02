#!/usr/bin/env bash
# Behavior checks for scripts/throwaway-stack. Runs with Bash, Python, a real git repository in a
# temporary directory and a fake docker; it never contacts a Docker daemon.
# The cases for Git Bash on Windows also run on Linux, with a fake uname and a fake cygpath.
set -euo pipefail

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/tests/windows.sh
. "$SCRIPTS/tests/windows.sh"
TEST_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
CHECKOUT="$TEST_ROOT/Stack-$(basename "$TEST_ROOT")"
project="tpstack-$(basename "$CHECKOUT" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9\n' '-')"
project+="-$(printf '%08x' "$(printf '%s' "$CHECKOUT" | cksum | cut -d ' ' -f 1)")"
directory="/tmp/$project-$(id -u)"
tree="$directory/tree"
trap 'rm -rf "$TEST_ROOT" "$directory"' EXIT

fail() {
    echo "FAIL: $*" >&2
    [ ! -s "$TEST_ROOT/output" ] || sed 's/^/  | /' "$TEST_ROOT/output" >&2
    exit 1
}

# The fake docker answers env_setup.py's `compose config` with the project's volume, or fails with
# FAKE_SETUP_ERROR. It answers any other `compose config` with FAKE_CONFIG, or with an isolated stack, or through the
# real Compose when FAKE_CONFIG is "real". `ps` answers FAKE_CONTAINERS and `volume ls` FAKE_VOLUMES. It logs every other call with the project and files that Compose would use.
# Like Compose, it reads to the end of its input in `compose exec -T worker`, and it runs there what follows.
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
case " $* " in
    " compose exec -T worker "*)
        echo "$1 $2 $3 $4 | ${COMPOSE_PROJECT_NAME:-} | ${MSYS_NO_PATHCONV:-}" >>"$DOCKER_LOG"
        cat >/dev/null
        shift 4
        exec "$@"
        ;;
    *" --env-file "*" config "*)
        [ -z "${FAKE_SETUP_ERROR:-}" ] || { echo "$FAKE_SETUP_ERROR" >&2; exit 1; }
        echo "$* | ${COMPOSE_PROJECT_NAME:-} |" >>"$DOCKER_LOG"
        echo '{"volumes": {"pgdata": {"name": "'"${COMPOSE_PROJECT_NAME:-}"'_pgdata"}}}'
        ;;
    *" config "*)
        [[ "$*" = *"--profile * config"* ]] || { echo "config leaves out services in profiles" >&2; exit 1; }
        [ "${FAKE_CONFIG:-}" != real ] || exec "$REAL_DOCKER" "$@"
        [ -n "${FAKE_CONFIG:-}" ] || FAKE_CONFIG='{"name": "PROJECT", "services": {"web": {"volumes":
            [{"type": "bind", "source": "TREE"}]}}, "networks": {"default": {"name": "PROJECT_default",
            "internal": true}}, "volumes": {"pgdata": {"name": "PROJECT_pgdata"}}}'
        FAKE_CONFIG="${FAKE_CONFIG//PROJECT/$COMPOSE_PROJECT_NAME}"
        tree="$PWD"
        if command -v cygpath >/dev/null; then tree="$(cygpath -m "$PWD")"; fi
        echo "${FAKE_CONFIG//TREE/$tree}"
        ;;
    " volume ls "*) printf '%s' "${FAKE_VOLUMES:-}" ;;
    " ps "*) printf '%s' "${FAKE_CONTAINERS:-}" ;;
    *) echo "$* | ${COMPOSE_PROJECT_NAME:-} | ${COMPOSE_FILE:-} | ${POSTGRES_PASSWORD:-} | ${TAXPROTEST_DEV_IMAGE:-}" >>"$DOCKER_LOG" ;;
esac
FAKE
chmod +x "$TEST_ROOT/bin/docker"
REAL_DOCKER="$(command -v docker || true)"
export REAL_DOCKER PATH="$TEST_ROOT/bin:$PATH" DOCKER_LOG="$TEST_ROOT/docker.log"
: >"$DOCKER_LOG"
# Nothing answers there, so a call that gets past the fake fails and never asks the real daemon.
export DOCKER_HOST=tcp://127.0.0.1:1

mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docs"
cp "$SCRIPTS/throwaway-stack" "$SCRIPTS/env_setup.py" "$CHECKOUT/scripts/"
cp "$SCRIPTS/../.env.example" "$SCRIPTS/../docker-compose.yml" "$CHECKOUT/"
# Python on Windows starts docker.exe whatever PATH has first, so this copy names the fake.
fake_docker="\"$(as_git_prints "$(command -v bash)")\", \"$(as_git_prints "$TEST_ROOT/bin/docker")\""
sed -i "s|\[\"docker\", \*args\]|[$fake_docker, *args]|" "$CHECKOUT/scripts/env_setup.py"
grep -qF "[$fake_docker, *args]" "$CHECKOUT/scripts/env_setup.py" || fail "env_setup.py would start the real docker"
echo .env >"$CHECKOUT/.gitignore"
echo "as committed" >"$CHECKOUT/docs/guide.md"
echo "gone" >"$CHECKOUT/docs/deleted.md"
git -C "$CHECKOUT" init --quiet
git -C "$CHECKOUT" -c core.autocrlf=false add .
echo "as edited" >"$CHECKOUT/docs/guide.md"
echo "new" >"$CHECKOUT/docs/new file.md"
rm "$CHECKOUT/docs/deleted.md"
echo "POSTGRES_PASSWORD=live-secret" >"$CHECKOUT/.env"

stack() { "$CHECKOUT/scripts/throwaway-stack" "$@" >"$TEST_ROOT/output" 2>&1; }
output_has() { grep -qF -- "$1" "$TEST_ROOT/output" || fail "expected '$1' in the output"; }
refused() {
    local expected="$1"
    shift
    if stack "$@"; then fail "went on: $*"; fi
    output_has "$expected"
}

# Before there is a stack
refused "run: scripts/throwaway-stack create" run true
FAKE_CONTAINERS=0123 refused "run: scripts/throwaway-stack remove" create
FAKE_VOLUMES=pgdata refused "run: scripts/throwaway-stack remove" create
[ ! -e "$directory" ] || fail "a refused create left a copy"
FAKE_SETUP_ERROR="no answer from Compose" refused "no answer from Compose" create
stack remove || fail "remove failed after a create that did not end"
: >"$DOCKER_LOG"

# create: the working files, with settings of its own
COMPOSE_PROJECT_NAME=taxprotest-django stack create || fail "create failed"
output_has "$tree"
[ "$(cat "$tree/docs/guide.md")" = "as edited" ] || fail "the copy lacks an uncommitted edit"
[ -f "$tree/docs/new file.md" ] || fail "the copy lacks an untracked file"
[ ! -e "$tree/docs/deleted.md" ] || fail "the copy has a deleted file"
if grep -q live-secret "$tree/.env"; then fail "the copy has the checkout's .env"; fi
if [ -n "$ON_WINDOWS" ]; then
    echo "SKIP: create, mode 700: Windows does not have it, and /tmp is the user's own folder there"
else
    [ "$(stat -c %a "$directory")" = 700 ] || fail "others can read the copy"
fi
grep -qx "UID=$(id -u)" "$tree/.env" || fail "the copy's containers would run as another user"
# env_setup.py asks for a running database, which must never be the live one.
[ -s "$DOCKER_LOG" ] || fail "create did not ask Compose about the database"
if grep -v "| $project |" "$DOCKER_LOG"; then fail "create asked about another project"; fi
if grep -E " (up|run|start|exec) " "$DOCKER_LOG"; then fail "create started something"; fi
refused "exists; run: scripts/throwaway-stack remove" create

# run: plain docker compose means the copy's project, whatever the shell has set
COMPOSE_PROJECT_NAME=taxprotest-django COMPOSE_FILE=docker-compose.prod.yml POSTGRES_PASSWORD=live-secret \
    stack run docker compose down -v || fail "run failed"
files="$tree/docker-compose.yml:$directory/overlay.yml"
if [ -n "$ON_WINDOWS" ]; then files="$(cygpath -m "$tree")/docker-compose.yml;$(cygpath -m "$directory")/overlay.yml"; fi
grep -qxF "compose down -v | $project | $files |  | " "$DOCKER_LOG" ||
    fail "docker compose did not act on the copy: $(cat "$DOCKER_LOG")"
COMPOSE_PROFILES=leaked COMPOSE_ENV_FILES=leaked stack run env || fail "run env failed"
if grep leaked "$TEST_ROOT/output"; then fail "the shell's settings reach the copy"; fi
stack run 'pwd && echo "one  shell" && false; echo after' && fail "run hid a failure"
output_has "$tree"
output_has "one  shell"
if grep -q after "$TEST_ROOT/output"; then fail "run went on after a failure"; fi
stack run printf '<%s>' "two words" || fail "run with arguments failed"
output_has "<two words>"
# Git Bash would give a Windows program C:/Program Files/Git/app/scripts.
stack run "$PYTHON" -c 'import sys; print("<" + sys.argv[1] + ">")' /app/scripts || fail "run with a container path failed"
output_has "</app/scripts>"

# Each way out that check_isolation looks for stops the command before it runs.
not_isolated() {
    : >"$DOCKER_LOG"
    FAKE_CONFIG="$2" refused "$1" run docker compose up -d
    [ ! -s "$DOCKER_LOG" ] || fail "a command ran although $1"
}
own='"networks": {"default": {"name": "PROJECT_default", "internal": true}}'
not_isolated "the project is named taxprotest-django" '{"name": "taxprotest-django", "services": {}, '"$own}"
not_isolated "service web sets container_name" \
    '{"name": "PROJECT", "services": {"web": {"container_name": "taxprotest-web"}}, '"$own}"
not_isolated "service web sets ports" '{"name": "PROJECT", "services": {"web": {"ports": [{}]}}, '"$own}"
not_isolated "service web sets network_mode" \
    '{"name": "PROJECT", "services": {"web": {"network_mode": "host"}}, '"$own}"
# The other containers that a service can name here can be the live ones.
not_isolated "service web sets pid" '{"name": "PROJECT", "services": {"web": {"pid": "host"}}, '"$own}"
not_isolated "service web sets ipc" \
    '{"name": "PROJECT", "services": {"web": {"ipc": "container:taxprotest-web"}}, '"$own}"
not_isolated "service web sets volumes_from" \
    '{"name": "PROJECT", "services": {"web": {"volumes_from": ["container:taxprotest-web"]}}, '"$own}"
not_isolated "service web sets external_links" \
    '{"name": "PROJECT", "services": {"web": {"external_links": ["taxprotest-postgres:db"]}}, '"$own}"
foreign=/etc named=/etc
if [ -n "$ON_WINDOWS" ]; then foreign="$(cygpath -m /etc)" named="$(cygpath -w /etc)"; fi
mounting() { printf '%s' '{"name": "PROJECT", "services": {"web": {"volumes": [{"type": "bind", "source": "'"$1"'"}]}}, '"$own}"; }
not_isolated "service web mounts $named" "$(mounting "$foreign")"
not_isolated "service web mounts " "$(mounting "TREE-of-another")"
not_isolated "service web mounts " "$(mounting "TREE/..")"
# Docker's own pipe on Windows, as Compose prints it, with which a container controls every other one.
not_isolated 'service web mounts the named pipe \\.\pipe\docker_engine' '{"name": "PROJECT", "services": {"web":
    {"volumes": [{"type": "npipe", "source": "\\\\.\\pipe\\docker_engine"}]}}, '"$own}"
not_isolated "volumes pgdata is not its own" \
    '{"name": "PROJECT", "services": {}, "volumes": {"pgdata": {"name": "taxprotest-django_pgdata"}}, '"$own}"
not_isolated "volumes pgdata is not its own" \
    '{"name": "PROJECT", "services": {}, "volumes": {"pgdata": {"name": "PROJECT_x", "external": true}}, '"$own}"
# With such options, a volume of its own is a folder of the host.
not_isolated "volume pgdata sets driver_opts" '{"name": "PROJECT", "services": {}, "volumes": {"pgdata":
    {"name": "PROJECT_pgdata", "driver": "local", "driver_opts": {"type": "none", "o": "bind", "device": "/etc"}}}, '"$own}"
not_isolated "network default reaches the internet" \
    '{"name": "PROJECT", "services": {}, "networks": {"default": {"name": "PROJECT_default"}}}'

not_isolated "service dev builds an image named shared" \
    '{"name": "PROJECT", "services": {"dev": {"build": {}, "image": "shared"}}, '"$own}"
# The overlay isolates what docker-compose.yml has today. Reading it needs Compose, but no daemon.
if [ -n "$REAL_DOCKER" ] && "$REAL_DOCKER" compose version >/dev/null 2>&1; then
    FAKE_CONFIG=real stack run true || fail "docker-compose.yml has something that the overlay does not isolate"
fi
if [ -n "$ON_WINDOWS" ]; then
    not_isolated 'nothing was run' "$(mounting "Q:/data")"
    output_has 'not isolated: service web mounts Q:\data'
    FAKE_CONFIG="$(mounting "$(cygpath -m "$tree" | tr '[:upper:]' '[:lower:]')")" stack run true ||
        fail "the copy's own mount is refused for its letter case"
    # Windows takes this for the same folder, so it must find the same stack.
    "$TEST_ROOT/$(basename "$CHECKOUT" | tr '[:lower:]' '[:upper:]')/scripts/throwaway-stack" run true \
        >"$TEST_ROOT/output" 2>&1 || fail "the checkout's stack is not found in another letter case"
    MSYS_NO_PATHCONV=1 stack run true || fail "run failed in a shell that converts no paths"
fi

# Another checkout of the same name has a stack of its own, or none.
other="$TEST_ROOT/other/$(basename "$CHECKOUT")"
mkdir "$TEST_ROOT/other"
cp -r "$CHECKOUT" "$other"
: >"$DOCKER_LOG"
if "$other/scripts/throwaway-stack" run true >"$TEST_ROOT/output" 2>&1; then
    fail "run used the stack of another checkout"
fi
output_has "no stack"
"$other/scripts/throwaway-stack" remove >"$TEST_ROOT/output" 2>&1 || fail "remove failed in another checkout"
if grep -qF -- "-p $project " "$DOCKER_LOG" || [ ! -d "$tree" ]; then fail "remove took another checkout's stack"; fi

# answer: a password prompt that drops what was typed too early
ask="$PYTHON"' -c "
import getpass, time
name = input(\"Username: \"); time.sleep(0.5)
print(\"got\", name, getpass.getpass(\"Password: \") == \"a=b\")"'
refused "answer <command> <prompt>=<answer>" answer true "no answer"
# The limit counts from the last output. Tried with 2 seconds in place of 120.
two_second_limit() {
    sed 's/time.monotonic() + 120/time.monotonic() + 2/' "$SCRIPTS/throwaway-stack" >"$CHECKOUT/scripts/throwaway-stack"
}
if [ -n "$ON_WINDOWS" ]; then
    echo "SKIP: answer, host commands: the script refuses them on Windows, where Python has no pty"
else
    stack answer "$ask" "Username:=admin" "Password:=a=b" || fail "answer failed"
    output_has "got admin True"
    refused "ended without asking 'Password:'" answer 'read -rp "Username: " name' "Username:=admin" "Password:=x"
    stack answer 'read -rp "Go on? " reply; exit 7' "Go on?=y" && fail "answer hid a failure"
    [ "$(stack answer 'read -rp "Go on? " reply; exit 7' "Go on?=y"; echo $?)" = 7 ] || fail "answer changed the exit code"

    two_second_limit
    stack answer 'read -rp "Go on? " reply; for i in 1 2 3 4 5 6; do sleep 0.6; echo "$i"; done' "Go on?=y" ||
        fail "answer stopped a command that kept printing"
    refused "without output: no prompt 'never'" answer 'sleep 20' "never=x"
    cp "$SCRIPTS/throwaway-stack" "$CHECKOUT/scripts/"
fi

# Git Bash on Windows, with fakes on Linux: python3 is a link to the Microsoft Store, and only `python` runs.
mkdir "$TEST_ROOT/windows"
printf '#!/usr/bin/env bash\necho "${FAKE_SYSTEM:-MINGW64_NT-10.0-26300}"\n' >"$TEST_ROOT/windows/uname"
printf '#!/usr/bin/env bash\necho "Python was not found" >&2\nexit 49\n' >"$TEST_ROOT/windows/python3"
printf '#!/usr/bin/env bash\nexec "%s" "$@"\n' "$(command -v "$PYTHON")" >"$TEST_ROOT/windows/python"
if [ -z "$ON_WINDOWS" ]; then
    printf '#!/usr/bin/env bash\n[ "$1" = -m ] && echo "C:$2"\n' >"$TEST_ROOT/windows/cygpath"
fi
chmod +x "$TEST_ROOT"/windows/*
windows_path() { PATH="$TEST_ROOT/windows:$PATH" cygpath -m "$1"; }
on_windows() { PATH="$TEST_ROOT/windows:$PATH" "$@"; }

for FAKE_SYSTEM in MINGW64_NT-10.0-26300 MSYS_NT-10.0-26300; do
    export FAKE_SYSTEM
    : >"$DOCKER_LOG"
    on_windows stack run docker compose down -v || fail "run failed on $FAKE_SYSTEM"
    files="$(windows_path "$tree")/docker-compose.yml;$(windows_path "$directory")/overlay.yml"
    grep -qxF "compose down -v | $project | $files |  | " "$DOCKER_LOG" ||
        fail "docker compose did not get Windows paths: $(cat "$DOCKER_LOG")"
done
on_windows stack run env || fail "run env failed on Windows"
output_has "COMPOSE_PATH_SEPARATOR=;"
output_has "MSYS_NO_PATHCONV=1"
on_windows not_isolated "service web mounts $named" "$(mounting "$foreign")"

# answer there: only a command in a service, whose Python has a pty. Everything else is refused first.
form="docker compose exec <service> <command...>"
: >"$DOCKER_LOG"
for command in "$ask" 'read -rp "Go on? " reply' 'docker compose exec -T worker true' 'docker compose exec worker' \
    'docker compose up -d' 'docker compose -p other exec worker true' 'docker compose execute worker true' \
    'docker compose exec worker true; docker compose down' 'docker compose exec worker true && touch x' \
    'docker compose exec worker true | cat' 'docker compose exec worker true >x' 'docker compose exec worker echo $HOME' \
    'docker compose exec worker echo "$HOME"' 'docker compose exec worker echo `id`' \
    'docker compose exec worker echo "`id`"' 'docker compose exec worker echo (x)' 'docker compose exec  worker true' \
    "docker compose exec worker echo \"it's\"; echo \"it's\"" $'docker compose exec worker true\ntouch x' \
    'touch x; docker compose exec worker true'; do
    on_windows refused "$form" answer "$command" "Go on?=y"
    output_has "answer \"docker compose exec worker sh -c 'echo \\\$HOME'\""
done
[ ! -s "$DOCKER_LOG" ] || fail "answer ran something that it refuses: $(cat "$DOCKER_LOG")"
if [ -n "$ON_WINDOWS" ]; then
    echo "SKIP: answer, in a service: the fake service runs here, where Python has no pty"
else
    in_worker="docker compose exec worker"
    printf 'of the caller' | {
        on_windows stack answer "$in_worker python${ask#"$PYTHON"}" "Username:=admin" "Password:=a=b" ||
            fail "answer failed in a service"
        [ "$(cat)" = "of the caller" ] || fail "answer took the caller's input"
    }
    output_has "got admin True"
    grep -qxF "compose exec -T worker | $project | 1" "$DOCKER_LOG" ||
        fail "answer did not ask the copy's worker: $(cat "$DOCKER_LOG")"
    on_windows refused "ended without asking 'Password:'" \
        answer "$in_worker bash -c 'read -rp \"Username: \" name'" "Username:=admin" "Password:=x"
    status=0
    on_windows stack answer "$in_worker bash -c 'read -rp \"Go on? \" reply; exit 7'" "Go on?=y" || status=$?
    [ "$status" = 7 ] || fail "answer changed the exit code of a service to $status"
    # What the refusal advises, and an escaped character outside quotes.
    on_windows stack answer "$in_worker sh -c 'read -rp \"Go on? \" reply; echo \"<\$reply>\" | tr y z; echo \$0' a\\;b" \
        "Go on?=y" || fail "answer refused quoted or escaped characters"
    output_has "<z>"
    output_has "a;b"
    FAKE_CONFIG='{"name": "taxprotest-django", "services": {}, '"$own}" \
        on_windows refused "the project is named taxprotest-django" answer "$in_worker true" "Go on?=y"
    two_second_limit
    on_windows refused "without output: no prompt 'never'" answer "$in_worker sleep 20" "never=x"
    cp "$SCRIPTS/throwaway-stack" "$CHECKOUT/scripts/"
fi

# What a container can leave in the copy: links to a file, a folder and nothing, by a relative and an absolute path.
# The absolute ones lead out of the copy, where nothing may be deleted.
outside="$TEST_ROOT/outside"
mkdir -p "$outside/folder"
echo "not of the copy" | tee "$outside/file" >"$outside/folder/file"
add_links() {
    mkdir -p "$tree/links/folder"
    touch "$tree/links/file" "$tree/links/folder/file" "$tree/links/gone" "$outside/gone"
    local place target
    for target in file folder gone; do
        for place in "" "$outside/"; do
            symlink "$place$target" "$tree/links/to-$target${place:+-outside}" "remove, a copy with links" || return 0
        done
    done
    # Only now, because Git Bash makes no link to what does not exist.
    rm "$tree/links/gone" "$outside/gone"
}
links_removed() {
    [ ! -e "$directory" ] || fail "remove left the copy$1: $(find "$directory")"
    [ -s "$outside/file" ] && [ -s "$outside/folder/file" ] || fail "remove followed a link$1"
}

# remove: only this project, with or without the copy
: >"$DOCKER_LOG"
add_links
stack remove || fail "remove failed"
grep -q "^compose -p $project .* down --volumes --remove-orphans --rmi local " "$DOCKER_LOG" ||
    fail "remove did not take the project down: $(cat "$DOCKER_LOG")"
grep -q " down .* | $project-taxprotest-dev$" "$DOCKER_LOG" || fail "remove named the shared dev image"
links_removed ""
stack remove || fail "remove failed without a copy"

# On Windows a create without python3 and without `mkdir -m`, and a remove that gives Docker Windows paths.
if [ -z "$ON_WINDOWS" ]; then
    printf '#!/usr/bin/env bash\n[ "$1" != -m ] || { echo "cannot change permissions" >&2; exit 1; }\nexec "%s" "$@"\n' \
        "$(command -v mkdir)" >"$TEST_ROOT/windows/mkdir"
    chmod +x "$TEST_ROOT/windows/mkdir"
fi
# The rm of Git Bash cannot delete a link that a container made to an absolute path, nor the folders around it. A link
# that Git Bash or Python makes on Windows is another kind, which it can delete, so rm is a fake there too.
cat >"$TEST_ROOT/windows/rm" <<'FAKE'
#!/usr/bin/env bash
exec find "${!#}" -depth ! -lname '/*' -delete
FAKE
chmod +x "$TEST_ROOT/windows/rm"
on_windows stack create || fail "create failed on Windows"
output_has "$tree"
add_links
: >"$DOCKER_LOG"
on_windows stack remove || fail "remove failed on Windows"
checkout="$(windows_path "$CHECKOUT")"
grep -qF -- " --project-directory $checkout -f $checkout/docker-compose.yml " "$DOCKER_LOG" ||
    fail "remove gave Docker no Windows paths: $(cat "$DOCKER_LOG")"
links_removed " on Windows"
if grep -q "cannot delete" "$TEST_ROOT/output"; then fail "remove reports an error although it deleted the copy"; fi

# Neither name runs Python 3: remove says what is left, and create says so and creates nothing.
on_windows stack create || fail "create failed on Windows"
mkdir "$tree/links"
if symlink "$outside/file" "$tree/links/to-file" "remove, a copy with links and no Python"; then links=1; else links=""; fi
cp "$TEST_ROOT/windows/python3" "$TEST_ROOT/windows/python"
if [ -n "$links" ]; then on_windows refused "delete it yourself: $(windows_path "$directory")" remove; fi
stack remove || fail "remove failed"
on_windows refused "neither python3 nor python runs Python 3" create
[ ! -e "$directory" ] || fail "a create without Python left a copy"

# A link that somebody else can put at a path in /tmp is not followed.
if [ -n "$ON_WINDOWS" ]; then
    echo "SKIP: remove, another user's link: -O is true for every path in Git Bash"
else
    ln -s /usr "$directory"
    stack remove || fail "remove failed on a link"
    [ -L "$directory" ] || fail "remove deleted what it does not own"
fi

echo "throwaway-stack checks passed"
