#!/usr/bin/env bash
# Behavior checks for scripts/production-status, .github/scripts/report-production, the command of
# .github/workflows/production-status.yml and scripts/update-local. Runs with Bash, jq, a real git repository in a
# temporary directory, and fake gh, docker, curl, sleep, ssh and ssh-keyscan; it never contacts GitHub, a Docker
# daemon, a server or a site.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/tests/windows.sh
source "$ROOT/scripts/tests/windows.sh"
need_jq
UNIX_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
export TEST_ROOT="$UNIX_ROOT" LOG="$UNIX_ROOT/log"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig" GIT_CONFIG_NOSYSTEM=1
git config --global user.name test
git config --global user.email test@example.invalid
git config --global init.defaultBranch main

mkdir "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
if [ "$2" = -i ]; then cat >"$TEST_ROOT/query"; echo "docker psql" >>"$LOG"; else echo "docker $*" >>"$LOG"; fi
if [ -n "${FAKE_LATE_IMPORT:-}" ] && grep -q "^docker compose build" "$LOG"; then FAKE_IMPORTS=3; fi
# A migration that is still to come: the command fails from the update until the containers are new.
if [ -n "${FAKE_MIGRATION:-}" ] && grep -q "^docker compose build" "$LOG"; then FAKE_IMPORTS=1 FAKE_STATE=running; fi
case "$*" in
    "exec -i taxprotest-postgres"*) [ -n "${FAKE_PSQL:-}" ] || exit 1; [ "$FAKE_PSQL" = none ] || echo "$FAKE_PSQL" ;;
    *check_running_imports)
        echo "${FAKE_LISTED:-harris candidate prepared 0b7e, prepared 2026-12-28}"
        case "${FAKE_IMPORTS:-0}" in
            0) echo "No import is running." ;;
            3) echo "CommandError: An import is running: harris property_import 77, started 2026-12-31 10:00 UTC" >&2 ;;
            *) echo "OperationalError: secret-host refused user secret" >&2 ;;
        esac
        exit "${FAKE_IMPORTS:-0}" ;;
    *show_published_data)
        [ -z "${FAKE_NO_DATA:-}" ] || { echo "Traceback: secret" >&2; exit 1; }
        echo "harris: published 2026" ;;
    version) exit "${FAKE_ENGINE:-0}" ;;
    *StartedAt*)
        [ -z "${FAKE_BEAT:-}" ] || { echo "$FAKE_BEAT same"; exit; }
        starts=$(($(cat "$TEST_ROOT/starts" 2>/dev/null || echo 0) + 1))
        echo "$starts" >"$TEST_ROOT/starts"
        [ "$starts" -le "${FAKE_CRASHES:-0}" ] && echo "running $starts" || echo "running steady" ;;
    inspect*"${FAKE_RUNNING:-nothing}") echo running ;;
    inspect*) [ -n "${FAKE_STATE:-}" ] || exit 1; echo "$FAKE_STATE" ;;
    "compose build"*) exit "${FAKE_BUILD:-0}" ;;
    "compose up"*) exit "${FAKE_UP:-0}" ;;
esac
FAKE
cat >"$TEST_ROOT/bin/curl" <<'FAKE'
#!/usr/bin/env bash
echo "curl ${!#}" >>"$LOG"
case "${!#}" in *"${FAKE_BROKEN_PAGE:-none}") printf 500 ;; *) printf 200 ;; esac
FAKE
# The log of a run as GitHub gives it: job, step, time, text.
cat >"$TEST_ROOT/bin/gh" <<'FAKE'
#!/usr/bin/env bash
echo "gh $*" >>"$LOG"
filter() { jq -r "${!#}" | tr -d '\r'; }
case "$1 $2" in
    "workflow run") [ -z "${FAKE_NO_START:-}" ] || exit 1; echo "${*: -1}" >"$TEST_ROOT/request" ;;
    "run list") request="$(cut -d= -f2 "$TEST_ROOT/request")"
        [ -z "${FAKE_NO_RUN:-}" ] || request=other
        echo "[{\"databaseId\": 1, \"displayTitle\": \"Production status by hand\"},
            {\"databaseId\": 2, \"displayTitle\": \"Production status $request\"}]" | filter "$@" ;;
    "run view")
        [ "$3" = 2 ] || exit 1
        if [ "$4" = --log ]; then
            sed $'s/^/Read the live site\tUNKNOWN STEP\t2026-12-31T20:02:43.1234567Z /' "$TEST_ROOT/run-log"
        else
            echo "{\"status\": \"completed\", \"conclusion\": \"${FAKE_CONCLUSION:-success}\"}" | filter "$@"
        fi ;;
esac
FAKE
printf '#!/usr/bin/env bash\n' >"$TEST_ROOT/bin/sleep"
chmod +x "$TEST_ROOT"/bin/*
export PATH="$TEST_ROOT/bin:$PATH"

MAIN="$TEST_ROOT/main"
git init --quiet --bare "$TEST_ROOT/origin.git"
git clone --quiet "$TEST_ROOT/origin.git" "$MAIN" 2>/dev/null
mkdir -p "$MAIN/scripts" "$MAIN/.github/scripts"
cp "$ROOT/scripts/production-status" "$ROOT/scripts/update-local" "$MAIN/scripts/"
cp "$ROOT/.github/scripts/report-production" "$MAIN/.github/scripts/"
printf '%s\n' .claude/ .deploy-state/ >"$MAIN/.gitignore"
git -C "$MAIN" add . && git -C "$MAIN" commit --quiet -m base && git -C "$MAIN" push --quiet -u origin main
git -C "$MAIN" worktree add --quiet --detach "$MAIN/.claude/worktrees/other"

run() {
    local script="$1" code=0
    shift
    : >"$LOG"; rm -f "$TEST_ROOT/starts"
    "$MAIN/scripts/$script" "$@" >"$TEST_ROOT/output" 2>"$TEST_ROOT/errors" || code=$?
    return "$code"
}
expect_exit() {
    local want="$1" code=0
    shift
    run "$@" || code=$?
    [ "$code" = "$want" ] || fail "'$*' exits $code, not $want: $(cat "$TEST_ROOT/output" "$TEST_ROOT/errors")"
}
expect_error() { grep -qF -- "$1" "$TEST_ROOT/errors" || fail "expected '$1', got: $(cat "$TEST_ROOT/errors")"; }
expect_line() { grep -qxF -- "$1" "$TEST_ROOT/output" || fail "expected '$1', got: $(cat "$TEST_ROOT/output")"; }

# The report: every line can be found in a log, and error text never gets into it.
report() { bash "$ROOT/.github/scripts/report-production" 2>&1; }
[ "$(report)" = "production: harris candidate prepared 0b7e, prepared 2026-12-28
production: No import is running.
production: harris: published 2026
production: /healthz/ 200
production: / 200
production: /brazos/ 200
production: /brazoria/ 200
production: imports exit 0" ] || fail "the report: $(report)"
running="$(FAKE_IMPORTS=3 report)"
grep -qx "production: An import is running: harris property_import 77, started 2026-12-31 10:00 UTC" <<<"$running" ||
    fail "the running import is not named"
broken="$(FAKE_IMPORTS=1 FAKE_STATE=exited FAKE_NO_DATA=1 FAKE_BROKEN_PAGE=/brazos/ \
    FAKE_LISTED=$'Candidates could not be listed: secret\nLINE 1: secret\n  ^\nHINT:  secret' report)"
if grep -q "LINE\|HINT\|\^" <<<"$broken"; then fail "a later line of an error is in the public report: $broken"; fi
if grep -qi "secret\|Traceback" <<<"$broken"; then fail "error text is in the public report: $broken"; fi
for line in "Candidates could not be listed" "check_running_imports failed; taxprotest-web is exited" \
    "show_published_data failed" "/brazos/ 500" "imports exit 1"; do
    grep -qxF "production: $line" <<<"$broken" || fail "expected '$line' in: $broken"
done

# The workflow sends the one command that the guide tells an operator to allow on the server, and no script.
cat >"$TEST_ROOT/bin/ssh" <<'FAKE'
#!/usr/bin/env bash
[ "${!#}" = "$ALLOWED" ] || { echo "command refused: ${!#}" >&2; exit 1; }
bash -c "${!#}"
FAKE
printf '#!/usr/bin/env bash\n' >"$TEST_ROOT/bin/ssh-keyscan"
chmod +x "$TEST_ROOT/bin/ssh" "$TEST_ROOT/bin/ssh-keyscan"
guide="$(grep -xF "cd '\$PROJECT_PATH' && bash .github/scripts/report-production" "$ROOT/docs/guides/DEPLOYMENT.md")" ||
    fail "the guide does not name the command of the workflow"
mkdir "$TEST_ROOT/home"
sent="$(cd "$TEST_ROOT" && HOME="$TEST_ROOT/home" PROJECT_PATH="$MAIN" ALLOWED="${guide/\$PROJECT_PATH/$MAIN}" \
    SSH_PRIVATE_KEY=key SERVER_HOST=host SERVER_PORT=22 SERVER_USER=user \
    bash -eo pipefail <(sed '1,/^        run: |/d; s/^          //' "$ROOT/.github/workflows/production-status.yml") 2>&1)" ||
    fail "the workflow: $sent"
[ "$sent" = "$(report)" ] || fail "the workflow shows: $sent"

# On the deployment host, also from a worktree of it: the live site itself, and no workflow.
mkdir "$MAIN/.deploy-state"
for script in production-status ../.claude/worktrees/other/scripts/production-status; do
    expect_exit 0 "$script"
    expect_line "harris: published 2026"
    if grep -q "^gh" "$LOG" || grep -q "production: \|imports exit" "$TEST_ROOT/output"; then fail "on the host: $(cat "$LOG" "$TEST_ROOT/output")"; fi
done
FAKE_IMPORTS=3 expect_exit 3 production-status
FAKE_IMPORTS=1 expect_exit 1 production-status
rmdir "$MAIN/.deploy-state"

# Elsewhere: the workflow, and never the stack of this computer.
export PRODUCTION_STATUS_SECONDS=0
report >"$TEST_ROOT/run-log"
expect_exit 0 production-status
expect_line "harris: published 2026"
expect_line "/ 200"
grep -q "^gh workflow run production-status.yml --ref main -f request=" "$LOG" || fail "it started something else"
if grep -q "^docker\|^curl" "$LOG"; then fail "it asked this computer: $(cat "$LOG")"; fi
sed -i 's/exit 0$/exit 3/' "$TEST_ROOT/run-log"
expect_exit 3 production-status
# A report that is cut off must not read as "no import".
sed -i '$d' "$TEST_ROOT/run-log"
expect_exit 1 production-status
expect_error "the report is not complete"
echo "Load key: error in libcrypto" >"$TEST_ROOT/run-log"
expect_exit 1 production-status
expect_error "has no report"
FAKE_CONCLUSION=failure expect_exit 1 production-status
expect_error "ended with failure"
FAKE_NO_RUN=1 expect_exit 1 production-status
expect_error "did not appear"
FAKE_NO_START=1 expect_exit 1 production-status
expect_error "could not start"
expect_exit 2 production-status now
expect_error "PRODUCTION_STATUS_SECONDS"
if grep -q "set -euo" "$TEST_ROOT/errors"; then fail "the usage shows code"; fi
FAKE_LISTED="brazos candidate awaiting_review 0b7e-11, prepared 2026-12-28, out of date: cannot be published" \
    report | grep -xF "production: brazos candidate awaiting_review 0b7e-11, prepared 2026-12-28, out of date: cannot be published" \
    >/dev/null || fail "a candidate that is out of date is not in the report"

# update-local: refuses before it changes anything.
export UPDATE_LOCAL_SECONDS=0
push_to_main() {
    [ -d "$TEST_ROOT/pusher" ] || git clone --quiet "$TEST_ROOT/origin.git" "$TEST_ROOT/pusher"
    (cd "$TEST_ROOT/pusher" && git pull --quiet && echo "$1" >"$1" && git add . && git commit --quiet -m "$1" && git push --quiet)
}
expect_refused() {
    local message="$1" before
    before="$(git -C "$MAIN" rev-parse HEAD)"
    expect_exit 1 update-local
    expect_error "$message"
    [ "$(git -C "$MAIN" rev-parse HEAD)" = "$before" ] || fail "it updated the code: $message"
    if grep -q "docker compose" "$LOG"; then fail "it touched the containers: $message"; fi
}
push_to_main one
mkdir "$MAIN/.deploy-state"; expect_refused "this is the deployment host"; rmdir "$MAIN/.deploy-state"
git -C "$MAIN" switch --quiet -c topic; expect_refused "is not on main"; git -C "$MAIN" switch --quiet main
echo "# x" >>"$MAIN/scripts/update-local"; expect_refused "uncommitted changes"; git -C "$MAIN" checkout --quiet .
FAKE_IMPORTS=3 expect_refused "wait for the import to end"
FAKE_IMPORTS=1 FAKE_STATE=running expect_refused "could not tell whether an import runs"
FAKE_IMPORTS=1 FAKE_STATE=restarting expect_refused "could not tell whether an import runs"
FAKE_IMPORTS=1 FAKE_ENGINE=1 expect_refused "docker does not answer"
# Only one of them runs: each can hold an import.
for container in taxprotest-web taxprotest-worker; do
    FAKE_IMPORTS=1 FAKE_STATE=exited FAKE_RUNNING=$container expect_refused "an import runs: $container is running"
done
FAKE_IMPORTS=1 FAKE_STATE=running FAKE_PSQL=harris expect_refused "wait for the import to end"
grep -q "data_countywriter" "$TEST_ROOT/query" || fail "it asked Postgres something else: $(cat "$TEST_ROOT/query")"
expect_exit 2 update-local now
if grep -q "set -euo" "$TEST_ROOT/errors"; then fail "the usage shows code"; fi

expect_exit 0 update-local
[ -f "$MAIN/one" ] || fail "the code is not updated"
[ "$(grep "^docker compose" "$LOG")" = "docker compose build web worker beat
docker compose up --detach --force-recreate web worker beat" ] || fail "the wrong steps: $(cat "$LOG")"
expect_line "/brazoria/ 200"
# Nothing runs, so nothing can be cut off. Also from a worktree, and when the code is already new.
FAKE_IMPORTS=1 FAKE_STATE=exited expect_exit 0 ../.claude/worktrees/other/scripts/update-local
grep -q "up --detach" "$LOG" || fail "a second run did not replace the containers"
FAKE_BUILD=1 expect_exit 1 update-local
if grep -q "up --detach" "$LOG"; then fail "it started containers after a failed build"; fi
FAKE_LATE_IMPORT=1 expect_exit 1 update-local
expect_error "the code is updated but the containers are not replaced"
if grep -q "up --detach" "$LOG"; then fail "it cut off an import that started during the build"; fi
FAKE_MIGRATION=1 FAKE_PSQL=none expect_exit 0 update-local
grep -q "up --detach" "$LOG" || fail "a migration kept the containers on the old image"
FAKE_MIGRATION=1 FAKE_PSQL=harris expect_exit 1 update-local
if grep -q "up --detach" "$LOG"; then fail "it cut off an import that only Postgres knew of"; fi
FAKE_UP=1 expect_exit 1 update-local
expect_error "the containers did not start"
FAKE_BEAT=exited expect_exit 1 update-local
expect_error "beat keeps restarting"
FAKE_BROKEN_PAGE=/brazos/ expect_exit 1 update-local
expect_error "/brazos/ answers 500"
FAKE_CRASHES=9 expect_exit 1 update-local
expect_error "beat keeps restarting"
UPDATE_LOCAL_SECONDS=60 FAKE_CRASHES=5 expect_exit 0 update-local
git -C "$MAIN" commit --quiet --allow-empty -m mine
expect_exit 1 update-local
expect_error "has commits that origin/main lacks"
push_to_main two
expect_exit 1 update-local
expect_error "cannot follow origin/main"
echo "scripts/production-status and scripts/update-local: all checks passed"
