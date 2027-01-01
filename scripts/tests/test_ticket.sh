#!/usr/bin/env bash
# Behavior checks for scripts/ticket. Runs with Bash, jq, real git repositories in a temporary directory,
# a git wrapper that can fail a fetch, and fake gh, docker, curl, sleep and ci-wait; it never
# contacts GitHub, a Docker daemon or a site.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/ticket"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
need_jq
UNIX_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
TEST_ROOT="$(as_git_prints "$UNIX_ROOT")"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig" GIT_CONFIG_NOSYSTEM=1
git config --global user.name test
git config --global user.email test@example.invalid
git config --global init.defaultBranch main

export LOG="$TEST_ROOT/log"
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/gh" <<'FAKE'
#!/usr/bin/env bash
set -o pipefail
# The filter of the real one ends its lines as Linux does, and a jq for Windows does not.
jq() { command jq "$@" | tr -d '\r'; }
echo "gh $*" >>"$LOG"
# Like the real one, it knows the repository only from the directory it runs in.
"$REAL_GIT" rev-parse --git-dir >/dev/null 2>&1 || { echo "gh: not a git repository" >&2; exit 1; }
case "$1 $2" in
    "issue view") case "$*" in
            *"--json state,url "*) echo "${FAKE_ISSUE:-OPEN} https://github.com/o/r/${FAKE_PARENT_KIND:-issues}/$3"; exit ;;
            *"--json url "*) [ "$3" != "${FAKE_NO_ISSUE:-}" ] || exit 1; echo "https://github.com/o/r/${FAKE_KIND:-issues}/$3"; exit ;;
            *"--json parent,blockedBy "*) [ -z "${FAKE_LINKS_DOWN:-}" ] || exit 1; cat "$TEST_ROOT/links-$3" 2>/dev/null || echo "parent null"; exit ;;
        esac
        if [ "$3" = "${FAKE_TAKEN:-}" ]; then echo "OPEN 1 true"; else echo "${FAKE_ISSUE:-OPEN 0 true}"; fi ;;
    "pr view") [ "${FAKE_NO_COMMIT:-}" != offline ] || exit 1; case "$*" in *"--json mergeCommit "*) [ "${FAKE_NO_COMMIT:-}" != error ] || exit 1; [ -z "${FAKE_NO_COMMIT:-}" ] && echo abc || echo ;; *) echo "${FAKE_PR:-MERGED abc}" ;; esac ;;
    "issue list") [ -z "${FAKE_LIST_DOWN:-}" ] || { echo "gh: no answer" >&2; exit 1; }; jq -r "${!#}" <<<"${FAKE_OPEN:-[]}" ;;
    "issue create") [ -z "${FAKE_CREATE_DOWN:-}" ] || exit 1
        made=$(($(cat "$TEST_ROOT/made" 2>/dev/null || echo 700) + 1))
        [ "$made" != "${FAKE_CREATE_STOPS_AT:-}" ] || exit 1
        echo "$made" >"$TEST_ROOT/made"
        cat >"$TEST_ROOT/body-$made"
        echo "https://github.com/o/r/issues/$made" ;;
    "issue edit")
        # Like the real one, it sets each link by itself: the parent is there when a blocker fails.
        edited="$3" was=""
        for word in "$@"; do
            case "$was" in --parent) echo "parent $word" >>"$TEST_ROOT/links-$edited" ;; esac
            [ -n "${FAKE_EDIT_DOWN:-}" ] && [ "$word" = "$FAKE_EDIT_DOWN" ] && exit 1
            case "$was" in --add-blocked-by) echo "blocker $word" >>"$TEST_ROOT/links-$edited" ;; esac
            was="$word"
        done
        if [[ "$*" = *"--body-file -"* ]]; then cat >"$TEST_ROOT/body-$edited"; fi ;;
    "pr merge") exit "${FAKE_MERGE:-0}" ;;
    "api "*) [ -z "${FAKE_API_DOWN:-}" ] || exit 1; jq -r "${!#}" <<<"${FAKE_BLOCKERS:-[]}" ;;
esac
FAKE
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
echo "docker $*" >>"$LOG"
if [ "$1" = inspect ]; then
    [ "${FAKE_SITE:-running}" != missing ] || { echo "No such object: ${!#}" >&2; exit 1; }
    echo "${FAKE_SITE:-running} 2026-12-29T18:30:00Z"
    exit
fi
# Another branch is merged during the first FAKE_RACE import checks.
raced="$(cat "$TEST_ROOT/raced" 2>/dev/null || echo 0)"
if [ "$raced" -lt "${FAKE_RACE:-0}" ]; then
    echo $((raced + 1)) >"$TEST_ROOT/raced"
    "$TEST_ROOT/push-to-main" race
elif [ -n "${FAKE_CANDIDATES:-}" ]; then
    printf '%s\n' "$FAKE_CANDIDATES"
fi
[ "${FAKE_IMPORTS:-0}" != 0 ] || echo "No import is running."
exit "${FAKE_IMPORTS:-0}"
FAKE
# The first fetch of a run fails while FAKE_COLLISION is set, as when two fetches lock one ref. Every
# fetch fails while FAKE_OFFLINE is set.
export TEST_ROOT REAL_GIT COLLIDED="$TEST_ROOT/collided"
REAL_GIT="$(command -v git)"
cat >"$TEST_ROOT/bin/git" <<'FAKE'
#!/usr/bin/env bash
if [ "$1" = fetch ] && [ -n "${FAKE_OFFLINE:-}" ]; then exit 1; fi
if [ "$1" = fetch ] && [ -n "${FAKE_COLLISION:-}" ] && [ ! -e "$COLLIDED" ]; then
    touch "$COLLIDED"
    echo "error: cannot lock ref" >&2
    exit 1
fi
exec "$REAL_GIT" "$@"
FAKE
printf '#!/usr/bin/env bash\n' >"$TEST_ROOT/bin/sleep"
# Commits file $1 to main on origin from another clone, so that $MAIN does not know of it.
cat >"$TEST_ROOT/push-to-main" <<'FAKE'
#!/usr/bin/env bash
set -e
cd "$TEST_ROOT/other"
git pull --quiet
echo "$1 $RANDOM" >"$1"
git add . && git commit --quiet -m "other $1" && git push --quiet
FAKE
chmod +x "$TEST_ROOT/push-to-main"
cat >"$TEST_ROOT/bin/curl" <<'FAKE'
#!/usr/bin/env bash
case "${!#}" in *"${FAKE_BROKEN_PAGE:-none}") printf 500 ;; *) printf 200 ;; esac
FAKE
chmod +x "$TEST_ROOT"/bin/*
export PATH="$UNIX_ROOT/bin:$PATH"

MAIN="$TEST_ROOT/main"
git init --quiet --bare "$TEST_ROOT/origin.git"
git clone --quiet "$TEST_ROOT/origin.git" "$MAIN" 2>/dev/null
mkdir -p "$MAIN/scripts" "$MAIN"/counties/{common,brazos,harris,templates}
touch "$MAIN"/counties/{common,brazos,harris}/apps.py "$MAIN/counties/templates/page.html"
cp "$SCRIPT" "$MAIN/scripts/ticket"
printf '#!/usr/bin/env bash\necho "ci-wait $*" >>"$LOG"\nexit "${FAKE_CI:-0}"\n' >"$MAIN/scripts/ci-wait"
chmod +x "$MAIN/scripts/ci-wait"
# The rest of this test runs as on the deployment host, except where it says otherwise.
mkdir "$MAIN/.deploy-state"
printf '#!/usr/bin/env bash\necho production-status >>"$LOG"\nprintf "%%s\\n" "$FAKE_PRODUCTION"\nexit "${FAKE_IMPORTS:-0}"\n' \
    >"$MAIN/scripts/production-status"
chmod +x "$MAIN/scripts/production-status"
printf '%s\n' .claude/ .deploy-state/ >"$MAIN/.gitignore"
echo base >"$MAIN/file"
git -C "$MAIN" add .
git -C "$MAIN" commit --quiet -m base
git -C "$MAIN" push --quiet -u origin main
git clone --quiet "$TEST_ROOT/origin.git" "$TEST_ROOT/other"
push_to_main() { "$TEST_ROOT/push-to-main" "$1"; }

run() { : >"$LOG"; rm -f "$COLLIDED" "$TEST_ROOT/raced"; "$MAIN/scripts/ticket" "$@" >"$TEST_ROOT/output" 2>&1; }
expect_stop() {
    local message="$1"
    shift
    if run "$@"; then fail "'$*' went on; expected: $message"; fi
    grep -qF -- "$message" "$TEST_ROOT/output" || fail "'$*': expected '$message', got: $(cat "$TEST_ROOT/output")"
}
expect_not_merged() { if grep -q "gh pr merge" "$LOG"; then fail "$1: it merged"; fi; }

# claim: only an open, unassigned issue that is ready for an agent and has no branch.
for state in "CLOSED 0 true" "OPEN 1 true" "OPEN 0 false"; do
    FAKE_ISSUE="$state" expect_stop "it is: $state" claim 7 topic
    if grep -qE "gh issue (edit|comment)" "$LOG"; then fail "a refused claim wrote to GitHub"; fi
done
# An issue can be ready for an agent and still wait for another one.
BLOCKERS='[{"number": 4, "state": "closed"}, {"number": 5, "state": "open"}, {"number": 6, "state": "open"}]'
FAKE_BLOCKERS="$BLOCKERS" expect_stop "issue 7 is blocked by open issues: 5 6" claim 7 topic
if grep -qE "gh issue (edit|comment)" "$LOG"; then fail "a blocked claim wrote to GitHub"; fi
grep -q "gh api .*/issues/7/dependencies/blocked_by" "$LOG" || fail "claim read another issue's blockers"
FAKE_API_DOWN=1 expect_stop "could not read what blocks issue 7" claim 7 topic
[ -z "$(git -C "$MAIN" branch --list "issue-7-*")" ] || fail "a refused claim made a branch"
expect_stop "scripts/ticket claim" claim x7 topic
[ ! -s "$LOG" ] || fail "claim used a bad issue number: $(cat "$LOG")"
push_to_main new
run claim 7 topic || fail "claim was refused: $(cat "$TEST_ROOT/output")"
W="$MAIN/.claude/worktrees/issue-7-topic"
[ -f "$W/new" ] || fail "claim started from an old origin/main"
[ "$(git -C "$W" branch --show-current)" = issue-7-topic ] || fail "claim made no worktree on its branch"
grep -q "gh issue edit 7 --add-assignee @me" "$LOG" || fail "claim did not assign the issue"
grep -q "gh issue comment 7 .*issue-7-topic" "$LOG" || fail "claim did not name the branch"
expect_stop "already has a branch" claim 7 other
# A closed blocker holds nothing up.
FAKE_BLOCKERS='[{"number": 4, "state": "closed"}]' run claim 9 topic || fail "a closed issue blocked a claim"
# Issue 77 has nothing to do with the branch of issue 7.
run claim 77 topic || fail "claim took another issue's branch for its own"

# claim: several issues that share one branch. All are checked before anything is made or written.
FAKE_TAKEN=12 expect_stop "issue 12 must be open" claim 11 12 shared
expect_stop "issue 77 already has a branch" claim 11 77 shared
expect_stop "scripts/ticket claim" claim 11 12
if grep -qE "gh issue (edit|comment)" "$LOG"; then fail "a refused claim wrote to GitHub"; fi
[ -z "$(git -C "$MAIN" branch --list "issue-11-*")" ] || fail "a refused claim made a branch"
BLOCKERS='[{"number": 5, "state": "open"}, {"number": 11, "state": "open"}]'
FAKE_BLOCKERS="$BLOCKERS" expect_stop "is blocked by open issues: 5" claim 12 11 shared
# Issues that share a branch do not hold each other up.
FAKE_BLOCKERS='[{"number": 11, "state": "open"}]' run claim 11 12 shared || fail "claim refused two issues: $(cat "$TEST_ROOT/output")"
[ "$(tail -n 1 "$TEST_ROOT/output")" = "$MAIN/.claude/worktrees/issue-11-12-shared" ] ||
    fail "claim did not print the shared worktree: $(cat "$TEST_ROOT/output")"
for issue in 11 12; do
    grep -q "gh issue edit $issue --add-assignee @me" "$LOG" || fail "claim did not assign issue $issue"
    grep -q "gh issue comment $issue .*issue-11-12-shared" "$LOG" || fail "claim did not comment on $issue"
done
for issue in 11 12; do
    expect_stop "issue $issue already has a branch" claim "$issue" other
done

# claim: the open issues that mention a claimed one are printed, and stop nothing. jq answers here, and gh
# has Go's regular expressions, which know no lookahead: try a changed pattern with the real gh.
OPEN='[
  {"number": 30, "title": "in the body", "body": "Build it with #40, first", "comments": []},
  {"number": 31, "title": "in a comment", "body": "", "comments": [{"body": "x"}, {"body": "Brief\nafter #40"}]},
  {"number": 32, "title": "as a link", "body": "https://github.com/o/r/issues/40", "comments": []},
  {"number": 33, "title": "another number", "body": "#401 and https://github.com/o/r/issues/401", "comments": []},
  {"number": 34, "title": "the other issue", "body": "see #41.", "comments": []},
  {"number": 40, "title": "itself", "body": "#40 goes with #41", "comments": []},
  {"number": 41, "title": "claimed with it", "body": "#41 goes with #40", "comments": []}]'
FAKE_LIST_DOWN=1 expect_stop "gh: no answer" claim 40 41 mentioned
if grep -qE "gh issue (edit|comment)" "$LOG"; then fail "a claim that could not read the issues wrote to GitHub"; fi
[ -z "$(git -C "$MAIN" branch --list "issue-40-*")" ] || fail "a claim that could not read the issues made a branch"
[ ! -e "$MAIN/.claude/worktrees/issue-40-41-mentioned" ] || fail "a claim that could not read the issues made a worktree"
FAKE_OPEN="$OPEN" run claim 40 41 mentioned || fail "a mention stopped the claim: $(cat "$TEST_ROOT/output")"
[ "$(grep "^open issue" "$TEST_ROOT/output")" = "open issue that mentions 40: 30 in the body
open issue that mentions 40: 31 in a comment
open issue that mentions 40: 32 as a link
open issue that mentions 41: 34 the other issue" ] || fail "the wrong issues are listed: $(cat "$TEST_ROOT/output")"
[ "$(tail -n 1 "$TEST_ROOT/output")" = "$MAIN/.claude/worktrees/issue-40-41-mentioned" ] ||
    fail "the worktree is not the last line: $(cat "$TEST_ROOT/output")"
# Without a limit, gh leaves out all but the newest 30.
grep -q "gh issue list --state open --limit 1000 " "$LOG" || fail "claim does not read all open issues"

# push: refuses uncommitted files, merges main in, and stops at a conflict before it pushes.
echo mine >"$W/file"
expect_stop "uncommitted" push issue-7-topic
git -C "$W" commit --quiet -am mine
git -C "$MAIN" worktree add --quiet --detach "$MAIN/.claude/worktrees/detached"
expect_stop "not on a branch of its own" push detached
expect_stop "not on a branch of its own" push ../..
push_to_main other
run push issue-7-topic || fail "push failed: $(cat "$TEST_ROOT/output")"
[ -f "$W/other" ] || fail "push did not merge main in"
tip="$(git -C "$W" rev-parse HEAD)"
[ "$(git -C "$TEST_ROOT/origin.git" rev-parse issue-7-topic)" = "$tip" ] || fail "the branch was not pushed"
grep -q "ci-wait $tip" "$LOG" || fail "push did not wait for CI on the tip"
# claim prints the full path, so push takes that too.
run push "$W" || fail "push refused the path that claim prints: $(cat "$TEST_ROOT/output")"
grep -q "ci-wait $tip" "$LOG" || fail "push by path waited on something else: $(cat "$LOG")"
expect_stop "not on a branch of its own" push "$MAIN"
expect_stop "no worktree $TEST_ROOT/nowhere" push "$TEST_ROOT/nowhere"
# The form in which claim prints it on Windows.
for path in C:/nowhere 'c:\nowhere'; do
    expect_stop "no worktree $path" push "$path"
    expect_stop "no worktree $path" land 9 "$path"
    expect_not_merged "no worktree"
done

# merge: each condition alone stops it.
FAKE_CI=1 expect_stop "CI has not passed" merge 9 "$tip"
expect_not_merged "failed CI"
FAKE_IMPORTS=3 expect_stop "an import is running" merge 9 "$tip"
expect_not_merged "running import"
FAKE_IMPORTS=1 expect_stop "check_running_imports failed with exit code 1" merge 9 "$tip"
expect_not_merged "failed import check"
# docker exec also exits with 1 when the container does not run. The reason is what the user needs.
FAKE_IMPORTS=1 FAKE_SITE=exited expect_stop \
    "the site is down: taxprotest-web is exited since 2026-12-29T18:30:00Z. Find" merge 9 "$tip"
expect_not_merged "stopped site"
grep -qxF "docker inspect -f {{.State.Status}} {{.State.FinishedAt}} taxprotest-web" "$LOG" ||
    fail "merge asked docker for something else: $(cat "$LOG")"
FAKE_IMPORTS=1 FAKE_SITE=paused expect_stop "the site is down: taxprotest-web is paused. Find" merge 9 "$tip"
expect_not_merged "paused site"
FAKE_IMPORTS=1 FAKE_SITE=missing expect_stop "docker cannot inspect taxprotest-web" merge 9 "$tip"
expect_not_merged "missing site"
expect_stop "full commit id" merge 9 "${tip:0:12}"
expect_not_merged "short commit"
FAKE_COLLISION=1 run merge 9 "$tip" || fail "merge did not retry a fetch: $(cat "$TEST_ROOT/output")"
run merge 9 "$tip" || fail "merge was refused: $(cat "$TEST_ROOT/output")"
grep -q "gh pr merge 9 --merge --match-head-commit $tip" "$LOG" || fail "merge is not tied to the commit"

# merge --no-candidates: a candidate of a named county that waits for a review, or is approved and can still
# be published, stops it (ADR-0024). The lines are those of check_running_imports.
line() { echo "$1 candidate $2 0b7e, prepared 2026-12-28${3:+, out of date: cannot be published}"; }
expect_waiting() {
    local county="$1" listed="$2" quoted="$3"
    FAKE_CANDIDATES="$listed" expect_stop \
        "a $county candidate waits: $quoted; apply it, or reject it (ADR-0024)" "${@:4}"
    expect_not_merged "waiting candidate"
}
for waiting in "$(line brazos awaiting_review)" "$(line brazos awaiting_review old)" "$(line brazos approved)"; do
    expect_waiting brazos "$waiting" "$waiting" merge 9 "$tip" --no-candidates brazos
    grep -qxF "$waiting" "$TEST_ROOT/output" || fail "the list is not printed: $(cat "$TEST_ROOT/output")"
    # Without the option the list is only printed.
    FAKE_CANDIDATES="$waiting" run merge 9 "$tip" || fail "a candidate stopped merge without the option"
    grep -qxF "$waiting" "$TEST_ROOT/output" || fail "the list is not printed without the option"
done
harmless="$(line brazos approved old)
$(line brazos prepared)
$(line harris awaiting_review)"
FAKE_CANDIDATES="$harmless" run merge 9 "$tip" --no-candidates brazos ||
    fail "a candidate that may stay stopped merge: $(cat "$TEST_ROOT/output")"
grep -q "gh pr merge 9 " "$LOG" || fail "merge with the option did not merge"
# Any named county counts, and any line of the list.
expect_waiting harris "$harmless" "$(line harris awaiting_review)" merge 9 "$tip" --no-candidates brazos,harris
FAKE_CANDIDATES="$(line brazos prepared)
Candidates could not be listed: no such column" \
    expect_stop "the candidates could not be listed" merge 9 "$tip" --no-candidates brazos
expect_not_merged "unread candidates"
FAKE_CANDIDATES="$(line brazos approved)" FAKE_IMPORTS=3 \
    expect_stop "an import is running" merge 9 "$tip" --no-candidates brazos
expect_not_merged "running import with the option"

# A misspelled county would match nothing and let the merge through. So would a wrong option.
expect_nothing_ran() { [ ! -s "$LOG" ] || fail "$1: it ran $(cat "$LOG")"; }
for command in "merge 9 $tip" "land 9 issue-7-topic"; do
    for county in brazoz common templates ../counties/brazos brazos/ "bra.os" "brazos|harris"; do
        # shellcheck disable=SC2086  # two arguments and a subcommand
        expect_stop "no county $county" $command --no-candidates "$county"
        expect_nothing_ran "county $county"
    done
    for list in brazos,,harris ,brazos brazos, ,; do
        # shellcheck disable=SC2086
        expect_stop "no county (an empty name in $list)" $command --no-candidates "$list"
        expect_nothing_ran "list $list"
    done
    # `read` takes only the first line, so the counties after it would not be checked.
    for list in $'brazos\nharris' $'brazos,\nharris'; do
        # shellcheck disable=SC2086
        expect_stop "no county (a line break in the list)" $command --no-candidates "$list"
        expect_nothing_ran "a list with a line break"
    done
    for option in "--no-candidates" "--no-candidate brazos" "brazos --no-candidates" "--no-candidates brazos harris"; do
        code=0
        # shellcheck disable=SC2086
        run $command $option || code=$?
        [ "$code" = 2 ] || fail "'$command $option' exits $code, not 2: $(cat "$TEST_ROOT/output")"
        grep -q "scripts/ticket merge" "$TEST_ROOT/output" || fail "'$option' does not show the usage"
        expect_nothing_ran "option $option"
    done
    code=0
    # shellcheck disable=SC2086
    run $command --no-candidates "" || code=$?
    [ "$code" = 2 ] || fail "an empty value exits $code, not 2"
    expect_nothing_ran "empty value"
done

# Another merge while the import check runs.
FAKE_RACE=1 expect_stop "does not contain origin/main" merge 9 "$tip"
expect_not_merged "main moved during the import check"
FAKE_COLLISION=1 run push issue-7-topic || fail "push did not retry a fetch: $(cat "$TEST_ROOT/output")"
tip="$(git -C "$W" rev-parse HEAD)"
push_to_main file
expect_stop "does not contain origin/main" merge 9 "$tip"
expect_not_merged "branch behind main"
expect_stop "conflicts" push issue-7-topic
[ "$(git -C "$TEST_ROOT/origin.git" rev-parse issue-7-topic)" = "$tip" ] || fail "a conflict was pushed"

# land: push, merge and confirm. It starts over when another branch is merged meanwhile.
run claim 20 land || fail "claim failed: $(cat "$TEST_ROOT/output")"
L="$MAIN/.claude/worktrees/issue-20-land"
echo land >"$L/land"
git -C "$L" add . && git -C "$L" commit --quiet -m land
cd "$TEST_ROOT"  # land works from any directory
run land 9 issue-20-land || fail "land failed: $(cat "$TEST_ROOT/output")"
landed="$(git -C "$L" rev-parse HEAD)"
grep -q "gh pr merge 9 --merge --match-head-commit $landed" "$LOG" || fail "land did not merge the tip"
grep -qxF "ci-wait abc --deploy" "$LOG" || fail "land did not confirm the merge commit: $(cat "$LOG")"
FAKE_RACE=1 run land 9 "$L" || fail "land did not start over: $(cat "$TEST_ROOT/output")"
[ "$(grep -c "gh pr merge" "$LOG")" = 1 ] || fail "land did not merge once: $(cat "$LOG")"
grep -q -- "--match-head-commit $(git -C "$L" rev-parse HEAD)" "$LOG" || fail "land merged an old tip"
git -C "$L" merge-base --is-ancestor origin/main HEAD || fail "land merged a branch behind main"
FAKE_RACE=9 expect_stop "main moved 3 times" land 9 issue-20-land
expect_not_merged "main kept moving"
FAKE_CI=1 expect_stop "" land 9 issue-20-land
expect_not_merged "failed CI in land"
FAKE_IMPORTS=3 expect_stop "an import is running" land 9 issue-20-land
expect_not_merged "running import in land"
if FAKE_MERGE=4 FAKE_PR="OPEN null" run land 9 issue-20-land; then fail "land went on after gh failed to merge"; fi
[ "$(grep -c "gh pr merge" "$LOG")" = 1 ] || fail "land took a failure of gh for a moved main"
# land passes the option on, also when it starts over: the fake docker lists nothing while main moves.
approved="$(line brazos approved)"
expect_waiting brazos "$approved" "$approved" land 9 issue-20-land --no-candidates brazos
expect_waiting brazos "$approved" "$approved" land 9 issue-20-land --no-candidates harris,brazos
FAKE_RACE=1 expect_waiting brazos "$approved" "$approved" land 9 issue-20-land --no-candidates brazos
grep -q "main moved; starting over" "$TEST_ROOT/output" || fail "land did not start over with the option"
FAKE_CANDIDATES="Candidates could not be listed: x" \
    expect_stop "the candidates could not be listed" land 9 issue-20-land --no-candidates brazos
expect_not_merged "unread candidates in land"
FAKE_CANDIDATES="$harmless" run land 9 issue-20-land --no-candidates brazos ||
    fail "land with the option failed: $(cat "$TEST_ROOT/output")"
grep -q "gh pr merge 9 " "$LOG" || fail "land with the option did not merge"
FAKE_CANDIDATES="$approved" run land 9 issue-20-land || fail "a candidate stopped land without the option"
# merge: what it says when gh does not. The answer to a merge that went through can be lost.
commit="$(git -C "$L" rev-parse HEAD)"
FAKE_PR="MERGED null" expect_stop "merged, but its merge commit is unknown" merge 9 "$commit"
FAKE_MERGE=1 run merge 9 "$commit" || fail "merge did not see that the pull request is merged"
grep -qxF "MERGED abc" "$TEST_ROOT/output" || fail "merge did not name the merge commit"
FAKE_MERGE=1 FAKE_PR="OPEN null" expect_stop "gh did not merge pull request 9" merge 9 "$commit"
FAKE_MERGE=1 FAKE_NO_COMMIT=offline expect_stop "may be merged" merge 9 "$commit"
# gh fails right after the merge, fails later, or does not know the commit yet.
for answer in offline error empty; do
    FAKE_NO_COMMIT="$answer" expect_stop "merged, but its merge commit is unknown" land 9 issue-20-land
    if grep -q -- "--deploy" "$LOG"; then fail "land confirmed without a commit ($answer)"; fi
done
FAKE_BROKEN_PAGE=/brazos/ expect_stop "not confirmed live" land 9 issue-20-land

# confirm: the deploy and every page.
run confirm "$tip" || fail "confirm failed: $(cat "$TEST_ROOT/output")"
grep -q "ci-wait $tip --deploy" "$LOG" || fail "confirm did not wait for the deploy"
push_to_main merged
merged="$(git -C "$TEST_ROOT/other" rev-parse HEAD)"
FAKE_COLLISION=1 run confirm "$merged" || fail "confirm failed after a fetch collision"
git -C "$MAIN" cat-file -e "$merged" || fail "confirm did not fetch the merge commit"
FAKE_OFFLINE=1 run confirm "$tip" || fail "confirm stopped at a failed fetch: $(cat "$TEST_ROOT/output")"
for page in /healthz/ / /brazos/; do
    grep -qxF "$page 200" "$TEST_ROOT/output" || fail "confirm did not check $page after a failed fetch"
done
FAKE_OFFLINE=1 expect_stop "could not fetch origin" merge 9 "$tip"
expect_not_merged "no fetch"
FAKE_BROKEN_PAGE=/brazos/ expect_stop "not confirmed live" confirm "$tip"
FAKE_CI=1 expect_stop "not confirmed live" confirm "$tip"

# On another computer production is asked, and never the stack that runs here.
rmdir "$MAIN/.deploy-state"
git -C "$W" merge --abort 2>/dev/null || true
run claim 21 elsewhere || fail "claim failed: $(cat "$TEST_ROOT/output")"
tip="$(git -C "$MAIN/.claude/worktrees/issue-21-elsewhere" rev-parse HEAD)"
expect_production_only() {
    grep -qx "production-status" "$LOG" || fail "$1 did not ask production"
    if grep -q "^docker" "$LOG"; then fail "$1 asked the stack of this computer: $(cat "$LOG")"; fi
}
PAGES="/healthz/ 200
/ 200
/brazos/ 200
/brazoria/ 200"
export FAKE_PRODUCTION="No import is running.
$PAGES"
run merge 9 "$tip" || fail "merge elsewhere was refused: $(cat "$TEST_ROOT/output")"
expect_production_only merge
FAKE_PRODUCTION="$(line brazos approved)" \
    expect_stop "a brazos candidate waits" merge 9 "$tip" --no-candidates brazos
expect_not_merged "a candidate that waits in production"
expect_production_only "merge --no-candidates"
FAKE_IMPORTS=3 expect_stop "an import is running" merge 9 "$tip"
expect_not_merged "an import that runs in production"
FAKE_IMPORTS=1 expect_stop "could not read the state of production" merge 9 "$tip"
expect_not_merged "unknown state of production"
expect_production_only "merge with an unknown state"
run confirm "$tip" || fail "confirm elsewhere failed: $(cat "$TEST_ROOT/output")"
expect_production_only confirm
# An import that runs does not make the pages wrong.
FAKE_IMPORTS=3 run confirm "$tip" || fail "a running import failed confirm"
FAKE_PRODUCTION="${PAGES/brazos\/ 200/brazos/ 500}" expect_stop "not confirmed live" confirm "$tip"
FAKE_PRODUCTION="" expect_stop "not confirmed live" confirm "$tip"
TICKET_SITE=http://site.invalid run confirm "$tip" || fail "confirm did not use TICKET_SITE"
if grep -q production-status "$LOG"; then fail "confirm asked production although TICKET_SITE is set"; fi

# publish: every file is checked before anything is written.
T="$TEST_ROOT/tickets"
new_tickets() {
    rm -rf "$T" "$TEST_ROOT/made" "$TEST_ROOT"/body-* "$TEST_ROOT"/links-*
    mkdir "$T"
    printf '# First thing\n\nText of {{02}} and {{ value }}.\n' >"$T/01-first.md"
    printf '# Second: it'"'"'s "quoted"\r\nBlocked by: 01, #692\r\nLabel: ready-for-human\r\n\r\nAfter {{01}}.\r\n' >"$T/02-second.md"
    printf '# Eighth\nBlocked by: 02\n\nNothing\n\nmore.\n' >"$T/08-eighth.md"
}
expect_refused() {
    expect_stop "$1" publish 707 "$T"
    if grep -qE "gh issue (create|edit)" "$LOG"; then fail "a refused publish wrote to GitHub: $1"; fi
    [ ! -e "$T/published" ] || fail "a refused publish left a record: $1"
}
export FAKE_ISSUE=OPEN
new_tickets; echo "no title" >"$T/03-x.md"; expect_refused "does not start with '# <title>'"
new_tickets; printf '# T\n\n' >"$T/03-x.md"; expect_refused "has no text"
new_tickets; printf '# T\nBlocked by: 08\n\nx\n' >"$T/03-x.md"; expect_refused "blocked by 8, which is no earlier file"
new_tickets; printf '# T\nBlocked by: 03\n\nx\n' >"$T/03-x.md"; expect_refused "blocked by 3, which is no earlier file"
new_tickets; printf '# T\nBlocked by: none\n\nx\n' >"$T/03-x.md"; expect_refused "'none' is no file number"
new_tickets; printf '# T\nLabel: ready\n\nx\n' >"$T/03-x.md"; expect_refused "'ready' is no label"
new_tickets; printf '# T\nx\n' >"$T/03-x.md"; expect_refused "expected 'Blocked by: '"
new_tickets; printf '# T\n\nx {{09}}\n' >"$T/03-x.md"; expect_refused "{{09}} names no file"
new_tickets; printf '# T\n\nx\n' >"$T/1-x.md"; expect_refused "two files have the number 1"
new_tickets; printf '# T\n\nx\n' >"$T/03.md"; expect_refused "is not named"
new_tickets; printf '# First thing\n\nx\n' >"$T/03-x.md"; expect_refused "files 1 and 3 have the same title"
new_tickets; printf '# First thing \t\n\nx\n' >"$T/03-x.md"; expect_refused "files 1 and 3 have the same title"
new_tickets; FAKE_NO_ISSUE=692 expect_refused "#692, which blocks a file, is no issue"
new_tickets; FAKE_KIND=pull expect_refused "#692, which blocks a file, is no issue"
new_tickets; FAKE_PARENT_KIND=pull expect_refused "707 is no issue"
new_tickets; FAKE_ISSUE=CLOSED expect_refused "issue 707 is CLOSED"
expect_stop "no ticket files" publish 707 "$TEST_ROOT/bin"
expect_stop "no folder" publish 707 "$T/none"
expect_stop "scripts/ticket publish" publish x707 "$T"

new_tickets
run publish 707 "$T" || fail "publish failed: $(cat "$TEST_ROOT/output")"
grep -qxF "gh issue create --title First thing --body-file -" "$LOG" || fail "file 1: $(cat "$LOG")"
grep -qxF "gh issue create --title Second: it's \"quoted\" --body-file -" "$LOG" || fail "file 2: $(cat "$LOG")"
grep -qxF "gh issue create --title Eighth --body-file -" "$LOG" || fail "file 8: $(cat "$LOG")"
expect_links() {
    [ "$(cat "$TEST_ROOT/links-701")" = "parent 707" ] && [ "$(cat "$TEST_ROOT/links-702")" = "parent 707
blocker 701
blocker 692" ] && [ "$(cat "$TEST_ROOT/links-703")" = "parent 707
blocker 702" ] || fail "the links are wrong: $(tail "$TEST_ROOT"/links-*)"
}
expect_links
[ "$(cat "$TEST_ROOT/body-701")" = "Text of #702 and {{ value }}." ] || fail "text 1: $(cat "$TEST_ROOT/body-701")"
[ "$(cat "$TEST_ROOT/body-702")" = "After #701." ] || fail "text 2: $(cat "$TEST_ROOT/body-702")"
[ "$(cat "$TEST_ROOT/body-703")" = "$(printf 'Nothing\n\nmore.')" ] || fail "text 8: $(cat "$TEST_ROOT/body-703")"
[ "$(grep -n "issue create\|issue edit .*--body-file\|--add-label" "$LOG" | tail -n 3 | cut -d: -f2)" = \
    "gh issue edit 701 --add-label ready-for-agent
gh issue edit 702 --add-label ready-for-human
gh issue edit 703 --add-label ready-for-agent" ] || fail "the labels are not last: $(cat "$LOG")"
expect_stop "is published already" publish 707 "$T"
if grep -qE "gh issue (create|edit)" "$LOG"; then fail "a second publish wrote to GitHub"; fi

# It goes on after a failure, and makes no ticket twice.
new_tickets
FAKE_CREATE_STOPS_AT=702 expect_stop "could not make the issue of file 2" publish 707 "$T"
if grep -q -- "--add-label" "$LOG"; then fail "an unfinished set got a label"; fi
expect_stop "started for another parent" publish 708 "$T"
FAKE_OPEN='[{"number": 701, "title": "First thing"}, {"number": 9, "title": "Eighth"}]' \
    expect_stop "open issue 9 has the title of file 8 already" publish 707 "$T"
if grep -q "issue create" "$LOG"; then fail "publish made an issue beside one of that title"; fi
sed -i '1s/$/ \t/' "$T/08-eighth.md"
FAKE_OPEN='[{"number": 9, "title": "Eighth"}]' \
    expect_stop "open issue 9 has the title of file 8 already" publish 707 "$T"
# The line that the message asks for counts without a line end too.
printf '8 9' >>"$T/published"
FAKE_OPEN='[{"number": 9, "title": "Eighth"}]' FAKE_CREATE_STOPS_AT=702 \
    expect_stop "could not make the issue of file 2" publish 707 "$T"
grep -qx "8 9" "$T/published" || fail "the added line was changed: $(cat "$T/published")"
sed -i '/^8 9$/d' "$T/published"
run publish 707 "$T" || fail "publish did not go on: $(cat "$TEST_ROOT/output")"
[ "$(grep -c "issue create" "$LOG")" = 2 ] || fail "publish made a ticket twice: $(cat "$LOG")"
[ "$(cat "$TEST_ROOT/body-701")" = "Text of #702 and {{ value }}." ] || fail "text 1 after a failure"
expect_links
# Each step alone fails. No label is set before the links and texts are right, and the next run goes on.
new_tickets
expect_unfinished() {
    expect_stop "$1" publish 707 "$T"
    if grep -qx complete "$T/published" 2>/dev/null; then fail "an unfinished set is recorded as complete: $1"; fi
}
FAKE_LIST_DOWN=1 expect_unfinished "could not read the open issues"
if grep -q "issue create" "$LOG"; then fail "publish made issues without knowing the open ones"; fi
FAKE_LINKS_DOWN=1 expect_unfinished "could not read the links of issue 701"
FAKE_EDIT_DOWN=--add-blocked-by expect_unfinished "could not link issue 702"
FAKE_EDIT_DOWN=--body-file expect_unfinished "could not complete issue 701"
if grep -q -- "--add-label" "$LOG"; then fail "an unfinished set got a label"; fi
FAKE_EDIT_DOWN=--add-label expect_unfinished "could not label issue 701"
run publish 707 "$T" || fail "publish did not finish: $(cat "$TEST_ROOT/output")"
if grep -q "issue create" "$LOG"; then fail "publish made a ticket twice"; fi
grep -qx complete "$T/published" || fail "a finished set is not recorded"
expect_links
# What publish adds to the record starts a line of its own.
new_tickets
printf 'parent 707\n8 9' >"$T/published"
run publish 707 "$T" || fail "publish refused a record without a last line end: $(cat "$TEST_ROOT/output")"
grep -qx "8 9" "$T/published" && grep -qx "1 701" "$T/published" || fail "the record is wrong: $(cat "$T/published")"
# PowerShell ends a line that it adds with a carriage return too.
new_tickets
printf 'parent 707\r\n8 9\r\n' >"$T/published"
run publish 707 "$T" || fail "publish refused a record from Windows: $(cat "$TEST_ROOT/output")"
grep -qxF "gh issue edit 9 --parent 707 --add-blocked-by 702" "$LOG" || fail "the added issue is not linked: $(cat "$LOG")"
printf 'parent 707\r\ncomplete\r\n' >"$T/published"
expect_stop "is published already" publish 707 "$T"
unset FAKE_ISSUE

FAKE_COLLISION=1 run claim 8 topic || fail "claim did not retry a fetch"
if run; then fail "no command was accepted"; fi
grep -q "scripts/ticket claim" "$TEST_ROOT/output" || fail "the usage is not shown"
echo "scripts/ticket: all checks passed"
