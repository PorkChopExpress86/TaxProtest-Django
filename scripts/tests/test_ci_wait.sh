#!/usr/bin/env bash
# Behavior checks for scripts/ci-wait. Runs with Bash, git, jq, and a fake gh executable;
# it never contacts GitHub.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/ci-wait"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "$TEST_ROOT/bin"
# The fake gh knows one run per workflow (11 for ci.yml, 22 for deploy.yml), only for the
# commit in FAKE_SHA. Each run is still going the first time its state is read. Deploy run 33,
# newer than 22, is another commit's.
cat >"$TEST_ROOT/bin/gh" <<'FAKE'
#!/usr/bin/env bash
printf 'hint: use gh event listen\n  - indented detail\n%s' "${FAKE_ERROR:+$FAKE_ERROR$'\n'}" >&2
case "$*" in
    "run list "*) if [ -n "${FAKE_NO_GH:-}" ]; then exit 4; fi ;;&
    "run list --workflow ci.yml --commit $FAKE_SHA "*) echo 11 ;;
    "run list --workflow deploy.yml "*)
        jq -n --arg title "Deploy $FAKE_SHA" --arg none "${FAKE_NO_DEPLOY:-}" \
            '[{databaseId: 33, displayTitle: "Deploy 0000000000000000000000000000000000000000"}]
            + (if $none == "" then [{databaseId: 22, displayTitle: $title}] else [] end)' |
            jq -r "${!#}"
        ;;
    "run view "*" --json status,conclusion "*)
        if [ ! -e "$FAKE_STATE/$3" ]; then
            touch "$FAKE_STATE/$3"
            echo "in_progress "
        elif [ "$3" = 11 ]; then
            echo "completed ${FAKE_CI:-success}"
        else
            echo "completed success"
        fi
        ;;
    "run view "*"Run smart deploy on remote"*) echo "${FAKE_STEP:-success}" ;;
    "run view "*" --json jobs "*) echo "  a job: reported" ;;
    "run view 11 --log-failed")
        while IFS= read -r line; do
            printf 'Quality gates\tRun test suite\t2026-12-26T15:53:01.7161414Z %s\n' "$line"
        done <<<"$FAKE_LOG"
        ;;
esac
FAKE
chmod +x "$TEST_ROOT/bin/gh"

repo="$TEST_ROOT/repo"
git init -q "$repo"
git -C "$repo" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m one
FAKE_SHA="$(git -C "$repo" rev-parse HEAD)"
export FAKE_SHA FAKE_STATE="$TEST_ROOT/state"

# Run ci-wait with the given arguments; sets output and status.
ci_wait() {
    rm -rf "$FAKE_STATE"
    mkdir "$FAKE_STATE"
    status=0
    output="$(cd "$repo" && PATH="$TEST_ROOT/bin:$PATH" CI_WAIT_POLL_SECONDS=0 \
        CI_WAIT_FIND_SECONDS="${FIND_SECONDS:-5}" bash "$SCRIPT" "$@" 2>&1)" || status=$?
}

ci_wait
[ "$status" = 0 ] || fail "a successful run exited $status: $output"
[[ "$output" == *"ci.yml: run 11 for ${FAKE_SHA:0:12}: success"*"a job: reported"* ]] ||
    fail "the run was not reported: $output"
[[ "$output" != *"hint:"* && "$output" != *"indented detail"* ]] || fail "gh hints shown: $output"
[[ "$output" != *deploy.yml* ]] || fail "deploy was awaited without --deploy: $output"

FAKE_CI=failure ci_wait HEAD --deploy
[ "$status" = 1 ] || fail "a failed run exited $status"
[[ "$output" != *deploy.yml* ]] || fail "deploy was awaited after failed CI: $output"
[[ "$output" == *"gh run view 11 --log-failed"* ]] || fail "no way to the log is named: $output"

# What failed is named, whichever step it was, and the rest of the log is left out.
red=$'\e[1m\e[31m' plain=$'\e[0m'
FAKE_LOG="noise FAILED in passing
ERROR    counties.x:file.py:9 noise in a captured log
FAIL: a shell check
ERROR: file or directory not found: x.py
${red}error[E0425]${plain}: cannot find value
${red}error${plain}: unused variable
test tests::reads_quotes ... FAILED
Diff in /app/crates/a.rs:1:
FAILED a/test_b.py::C::test_d - AssertionError
ERROR a/test_b.py::C::test_e
SUBFAILED(x) a/test_b.py::C::test_f
E501 Line too long (102 > 100)
   --> a/b.py:212:101
would reformat /app/a/c.py
a/d.py:3: error: Incompatible types
##[error]Process completed with exit code 1." FAKE_CI=failure ci_wait
for part in "FAILED a/test_b.py::C::test_d" "ERROR a/test_b.py::C::test_e" "SUBFAILED(x)" \
    "FAIL: a shell check" "ERROR: file or directory" "error[E0425]: cannot" "error: unused" \
    "test tests::reads_quotes ... FAILED" "Diff in /app/crates/a.rs" "E501 Line too long" "--> a/b.py:212:101" "would reformat /app/a/c.py" "a/d.py:3: error:"; do
    [[ "$output" == *"$part"* ]] || fail "the failure '$part' was not named: $output"
done
[[ "$output" != *noise* && "$output" != *"2026-12-26T"* ]] || fail "the log was not cut down: $output"
FAKE_LOG="$(printf 'FAILED test_%s\n' {1..45})" FAKE_CI=failure ci_wait
[[ "$output" == *"FAILED test_30"$'\n'*"and 15 more"* && "$output" != *test_31* ]] ||
    fail "a long list was not cut short: $output"

FAKE_CI=cancelled ci_wait
[ "$status" = 1 ] || fail "a cancelled run exited $status"
[[ "$output" == *"newer push"* ]] || fail "a cancelled run was not explained: $output"

ci_wait "$FAKE_SHA" --deploy
[ "$status" = 0 ] || fail "a deployed commit exited $status: $output"
[[ "$output" == *"deploy.yml: run 22"* ]] || fail "the deploy was not reported: $output"

FAKE_STEP=skipped ci_wait --deploy
[ "$status" = 1 ] || fail "a skipped deploy exited $status"
[[ "$output" == *"NOT deployed (deploy step: skipped)"* ]] || fail "unclear skip: $output"

FAKE_NO_DEPLOY=1 FIND_SECONDS=0 ci_wait --deploy
[ "$status" = 1 ] || fail "a missing deploy run exited $status"

# A commit with no run of its own never reads another commit's run.
git -C "$repo" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m two
FAKE_ERROR="gh: not logged in" FIND_SECONDS=0 ci_wait
[[ "$output" == *"not logged in"* && "$output" != *"hint:"* ]] || fail "gh's error was lost: $output"
[ "$status" = 1 ] || fail "a commit without a run exited $status"
[[ "$output" == *"no run for"* ]] || fail "the missing run was not reported: $output"

# With an origin that does not have the commit, there is nothing to wait for.
git clone -q --bare "$repo" "$TEST_ROOT/empty.git" 2>/dev/null
git -C "$repo" remote add origin "$TEST_ROOT/empty.git"
git -C "$repo" fetch -q origin
git -C "$repo" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m unpushed
started=$SECONDS
FIND_SECONDS=20 ci_wait
[ $((SECONDS - started)) -lt 10 ] || fail "an unpushed commit was waited on"
[ "$status" = 1 ] || fail "an unpushed commit exited $status: $output"
[[ "$output" == *"is on no branch of origin"* ]] || fail "an unpushed commit was not explained: $output"
# When gh cannot say whether it has a run, gh's error is the reason to show.
FAKE_NO_GH=1 FAKE_ERROR="gh: not logged in" FIND_SECONDS=0 ci_wait
[ "$status" = 1 ] || fail "a failing gh exited $status: $output"
[[ "$output" == *"not logged in"* && "$output" != *"push it first"* ]] || fail "gh's error was lost: $output"
# One that a force-push replaced has a run.
FAKE_SHA="$(git -C "$repo" rev-parse HEAD)" ci_wait
[ "$status" = 0 ] || fail "a replaced commit with a run exited $status: $output"
# Another checkout can have pushed it since this one last fetched.
unpushed="$(git -C "$repo" rev-parse HEAD)"
git -C "$repo" push -q "$TEST_ROOT/empty.git" HEAD:refs/heads/elsewhere
FAKE_SHA="$unpushed" ci_wait
[ "$status" = 0 ] || fail "a commit pushed from elsewhere exited $status: $output"
git -C "$repo" remote remove origin

# A commit that is only on origin, as a merge on GitHub leaves it, is fetched.
git clone -q "$repo" "$TEST_ROOT/github" 2>/dev/null
git -C "$repo" remote add origin "$TEST_ROOT/github"
git -C "$TEST_ROOT/github" -c user.name=t -c user.email=t@example.invalid \
    commit -q --allow-empty -m merge
FAKE_SHA="$(git -C "$TEST_ROOT/github" rev-parse HEAD)"
ci_wait "$FAKE_SHA"
[ "$status" = 0 ] || fail "a commit only on origin exited $status: $output"

# So is a branch of origin that has moved on, instead of waiting on the commit it had before.
git -C "$TEST_ROOT/github" -c user.name=t -c user.email=t@example.invalid \
    commit -q --allow-empty -m "next merge"
FAKE_SHA="$(git -C "$TEST_ROOT/github" rev-parse HEAD)"
ci_wait "origin/$(git -C "$TEST_ROOT/github" branch --show-current)"
[ "$status" = 0 ] || fail "a stale branch of origin exited $status: $output"

ci_wait no-such-commit
[ "$status" = 2 ] || fail "an unknown commit exited $status"
[[ "$output" == *"no commit 'no-such-commit' here or on a branch of origin"* ]] || fail "unclear: $output"
# Without a connection, an id is still waited on, but a name can be out of date.
git -C "$repo" remote set-url origin "$TEST_ROOT/unreachable"
ci_wait "$FAKE_SHA"
[ "$status" = 0 ] || fail "a known commit without a connection exited $status: $output"
ci_wait "origin/$(git -C "$TEST_ROOT/github" branch --show-current)"
[ "$status" = 2 ] || fail "a name that may be out of date exited $status: $output"
[[ "$output" == *"may be out of date"*"give a commit id"* ]] || fail "unclear: $output"

ci_wait --nope
[ "$status" = 2 ] || fail "an unknown flag exited $status"

echo "All ci-wait checks passed."
