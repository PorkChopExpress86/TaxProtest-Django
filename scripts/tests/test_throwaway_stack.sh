#!/usr/bin/env bash
# Behavior checks for scripts/throwaway-stack. Runs with Bash, Python, a real git repository in a
# temporary directory and a fake docker; it never contacts a Docker daemon.
set -euo pipefail

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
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
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
case " $* " in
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
        echo "${FAKE_CONFIG//TREE/$PWD}"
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

mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docs"
cp "$SCRIPTS/throwaway-stack" "$SCRIPTS/env_setup.py" "$CHECKOUT/scripts/"
cp "$SCRIPTS/../.env.example" "$SCRIPTS/../docker-compose.yml" "$CHECKOUT/"
echo .env >"$CHECKOUT/.gitignore"
echo "as committed" >"$CHECKOUT/docs/guide.md"
echo "gone" >"$CHECKOUT/docs/deleted.md"
git -C "$CHECKOUT" init --quiet
git -C "$CHECKOUT" add .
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
[ "$(stat -c %a "$directory")" = 700 ] || fail "others can read the copy"
grep -qx "UID=$(id -u)" "$tree/.env" || fail "the copy's containers would run as another user"
# env_setup.py asks for a running database, which must never be the live one.
[ -s "$DOCKER_LOG" ] || fail "create did not ask Compose about the database"
if grep -v "| $project |" "$DOCKER_LOG"; then fail "create asked about another project"; fi
if grep -E " (up|run|start|exec) " "$DOCKER_LOG"; then fail "create started something"; fi
refused "exists; run: scripts/throwaway-stack remove" create

# run: plain docker compose means the copy's project, whatever the shell has set
COMPOSE_PROJECT_NAME=taxprotest-django COMPOSE_FILE=docker-compose.prod.yml POSTGRES_PASSWORD=live-secret \
    stack run docker compose down -v || fail "run failed"
grep -qxF "compose down -v | $project | $tree/docker-compose.yml:$directory/overlay.yml |  | " "$DOCKER_LOG" ||
    fail "docker compose did not act on the copy: $(cat "$DOCKER_LOG")"
COMPOSE_PROFILES=leaked COMPOSE_ENV_FILES=leaked SKIP_DATA_DOWNLOAD=leaked stack run env || fail "run env failed"
if grep leaked "$TEST_ROOT/output"; then fail "the shell's settings reach the copy"; fi
stack run 'pwd && echo "one  shell" && false; echo after' && fail "run hid a failure"
output_has "$tree"
output_has "one  shell"
if grep -q after "$TEST_ROOT/output"; then fail "run went on after a failure"; fi
stack run printf '<%s>' "two words" || fail "run with arguments failed"
output_has "<two words>"

# Every way out of the isolation stops the command before it runs.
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
not_isolated "service web mounts /etc" \
    '{"name": "PROJECT", "services": {"web": {"volumes": [{"type": "bind", "source": "/etc"}]}}, '"$own}"
not_isolated "volumes pgdata is not its own" \
    '{"name": "PROJECT", "services": {}, "volumes": {"pgdata": {"name": "taxprotest-django_pgdata"}}, '"$own}"
not_isolated "volumes pgdata is not its own" \
    '{"name": "PROJECT", "services": {}, "volumes": {"pgdata": {"name": "PROJECT_x", "external": true}}, '"$own}"
not_isolated "network default reaches the internet" \
    '{"name": "PROJECT", "services": {}, "networks": {"default": {"name": "PROJECT_default"}}}'

not_isolated "service dev builds an image named shared" \
    '{"name": "PROJECT", "services": {"dev": {"build": {}, "image": "shared"}}, '"$own}"
# The overlay isolates what docker-compose.yml has today. Reading it needs Compose, but no daemon.
if [ -n "$REAL_DOCKER" ] && "$REAL_DOCKER" compose version >/dev/null 2>&1; then
    FAKE_CONFIG=real stack run true || fail "docker-compose.yml has something that the overlay does not isolate"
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
ask='python3 -c "
import getpass, time
name = input(\"Username: \"); time.sleep(0.5)
print(\"got\", name, getpass.getpass(\"Password: \") == \"a=b\")"'
stack answer "$ask" "Username:=admin" "Password:=a=b" || fail "answer failed"
output_has "got admin True"
refused "ended without asking 'Password:'" answer 'read -rp "Username: " name' "Username:=admin" "Password:=x"
stack answer 'read -rp "Go on? " reply; exit 7' "Go on?=y" && fail "answer hid a failure"
[ "$(stack answer 'read -rp "Go on? " reply; exit 7' "Go on?=y"; echo $?)" = 7 ] || fail "answer changed the exit code"
refused "answer <command> <prompt>=<answer>" answer true "no answer"

# The limit counts from the last output. Tried with 2 seconds in place of 120.
sed 's/time.monotonic() + 120/time.monotonic() + 2/' "$SCRIPTS/throwaway-stack" >"$CHECKOUT/scripts/throwaway-stack"
stack answer 'read -rp "Go on? " reply; for i in 1 2 3 4 5 6; do sleep 0.6; echo "$i"; done' "Go on?=y" ||
    fail "answer stopped a command that kept printing"
refused "without output: no prompt 'never'" answer 'sleep 20' "never=x"
cp "$SCRIPTS/throwaway-stack" "$CHECKOUT/scripts/"

# remove: only this project, with or without the copy
: >"$DOCKER_LOG"
stack remove || fail "remove failed"
grep -q "^compose -p $project .* down --volumes --remove-orphans --rmi local " "$DOCKER_LOG" ||
    fail "remove did not take the project down: $(cat "$DOCKER_LOG")"
grep -q " down .* | $project-taxprotest-dev$" "$DOCKER_LOG" || fail "remove named the shared dev image"
[ ! -e "$directory" ] || fail "remove left the copy"
stack remove || fail "remove failed without a copy"

# A link that somebody else can put at a path in /tmp is not followed.
ln -s /usr "$directory"
stack remove || fail "remove failed on a link"
[ -L "$directory" ] || fail "remove deleted what it does not own"

echo "throwaway-stack checks passed"
