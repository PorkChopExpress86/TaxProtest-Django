#!/usr/bin/env bash
# Behavior checks for scripts/worktree-done. Runs with Bash, real git repositories in a temporary
# directory, wrappers around git and ps that can fail a fetch or a worktree's removal and end a process, and
# fake docker and sleep; it never contacts GitHub or a Docker daemon.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/worktree-done"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
UNIX_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
TEST_ROOT="$(as_git_prints "$UNIX_ROOT")"
copy=""     # a directory that a test makes in the real /tmp
waiting=()  # processes that a test started
clean_up() {
    [ "${#waiting[@]}" -eq 0 ] || kill "${waiting[@]}" 2>/dev/null || true
    rm -rf "$TEST_ROOT" ${copy:+"$copy"}
}
trap clean_up EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig" GIT_CONFIG_NOSYSTEM=1
git config --global user.name test
git config --global user.email test@example.invalid
git config --global init.defaultBranch main

# The fake docker knows the containers of the project in FAKE_INSTANCE. FAKE_DOCKER is a command
# it runs first, once the script has checked the branches.
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
eval "${FAKE_DOCKER:-}"
case "$*" in
    "ps -aq --filter label=com.docker.compose.project=${FAKE_INSTANCE:-none}") echo 0123456789ab ;;
    "volume ls -q --filter label=com.docker.compose.project=${FAKE_VOLUME:-none}") echo tpstack_pgdata ;;
    "ps -aq --filter "* | "volume ls -q --filter "*) ;;
    *) exit 1 ;;
esac
FAKE
# The first fetch fails while FAKE_COLLISION is set, as when two fetches lock one ref. While FAKE_HELD is
# set, Git deletes the files and the registration of a worktree that it removes, and fails: "all" leaves the
# folder there, "nothing" does not.
export REAL_GIT COLLIDED="$TEST_ROOT/collided"
REAL_GIT="$(command -v git)"
cat >"$TEST_ROOT/bin/git" <<'FAKE'
#!/usr/bin/env bash
if [ "$1" = fetch ] && [ -n "${FAKE_COLLISION:-}" ] && [ ! -e "$COLLIDED" ]; then
    touch "$COLLIDED"
    exit 1
fi
if [ "$1 $2" = "worktree remove" ] && [ -n "${FAKE_HELD:-}" ]; then
    "$REAL_GIT" "$@"
    [ "$FAKE_HELD" = nothing ] || mkdir "$3"
    echo "error: failed to delete '$3': Permission denied" >&2
    exit 255
fi
exec "$REAL_GIT" "$@"
FAKE
# FAKE_PS is a command that ps runs first, once the script has found the processes.
export REAL_PS
REAL_PS="$(command -v ps)"
cat >"$TEST_ROOT/bin/ps" <<'FAKE'
#!/usr/bin/env bash
eval "${FAKE_PS:-}"
exec "$REAL_PS" "$@"
FAKE
REAL_SLEEP="$(command -v sleep)"
printf '#!/usr/bin/env bash\n' >"$TEST_ROOT/bin/sleep"
chmod +x "$TEST_ROOT"/bin/*
export PATH="$UNIX_ROOT/bin:$PATH"

MAIN="$TEST_ROOT/main"
git init --quiet --bare "$TEST_ROOT/origin.git"
git clone --quiet "$TEST_ROOT/origin.git" "$MAIN" 2>/dev/null
mkdir "$MAIN/scripts"
cp "$SCRIPT" "$MAIN/scripts/worktree-done"
echo "var/" >"$MAIN/.gitignore"
git -C "$MAIN" add .
git -C "$MAIN" commit --quiet -m base
git -C "$MAIN" push --quiet -u origin main

# Make worktree and branch $1 with one commit, pushed with its upstream set as the guide says.
make_worktree() {
    git -C "$MAIN" worktree add --quiet --no-track "$TEST_ROOT/wt/$1" -b "$1" origin/main 2>/dev/null
    git -C "$TEST_ROOT/wt/$1" commit --quiet --allow-empty -m "work on $1"
    git -C "$TEST_ROOT/wt/$1" push --quiet -u origin "$1"
}

# Merge branch $1 on origin, as GitHub does: the main checkout does not have the merge.
merge() {
    rm -rf "$TEST_ROOT/github"
    git clone --quiet "$TEST_ROOT/origin.git" "$TEST_ROOT/github"
    git -C "$TEST_ROOT/github" merge --quiet --no-ff -m "Merge $1" "origin/$1"
    git -C "$TEST_ROOT/github" push --quiet origin main
}

run() { "$MAIN/scripts/worktree-done" "$@" >"$TEST_ROOT/output" 2>&1; }

has_worktree() { [ -d "$TEST_ROOT/wt/$1" ]; }
has_local() { git -C "$MAIN" show-ref --quiet --verify "refs/heads/$1"; }
has_pushed() { git -C "$TEST_ROOT/origin.git" show-ref --quiet --verify "refs/heads/$1"; }

# Worktree $1 is refused with a message holding $2, and nothing of it is removed.
expect_refused() {
    local name="$1" message="$2"
    shift 2
    if run "$name" "$@"; then fail "$name was removed; expected: $message"; fi
    grep -qF -- "$message" "$TEST_ROOT/output" ||
        fail "$name: expected '$message', got: $(cat "$TEST_ROOT/output")"
    has_worktree "$name" || fail "$name: the refused run removed the worktree"
    has_local "$name" || fail "$name: the refused run removed the local branch"
}

expect_removed() {
    local name="$1"
    shift
    run "$name" "$@" || fail "$name was refused: $(cat "$TEST_ROOT/output")"
    if has_worktree "$name"; then fail "$name: the worktree is still there"; fi
    if has_local "$name"; then fail "$name: the local branch is still there"; fi
    if has_pushed "$name"; then fail "$name: origin still has the branch"; fi
}

make_worktree collided
merge collided
FAKE_COLLISION=1 expect_removed collided
[ -e "$COLLIDED" ] || fail "no fetch was made to fail"

# A pushed branch that is not merged, which `git branch -d` would delete.
make_worktree unmerged
expect_refused unmerged "not in origin/main"
has_pushed unmerged || fail "the refused run removed the pushed branch"
grep -q "work on unmerged" "$TEST_ROOT/output" || fail "the unmerged commit is not listed"

# Merged, but with a later commit that was never pushed.
make_worktree local-ahead
merge local-ahead
git -C "$TEST_ROOT/wt/local-ahead" commit --quiet --allow-empty -m "later work"
expect_refused local-ahead "not in origin/main"

# Merged, but another checkout pushed a later commit to the branch.
make_worktree origin-ahead
merge origin-ahead
git -C "$TEST_ROOT/github" checkout --quiet origin-ahead
git -C "$TEST_ROOT/github" commit --quiet --allow-empty -m "work from elsewhere"
git -C "$TEST_ROOT/github" push --quiet origin origin-ahead
expect_refused origin-ahead "not in origin/main"
has_pushed origin-ahead || fail "the refused run removed the pushed branch"

make_worktree untracked
merge untracked
echo notes >"$TEST_ROOT/wt/untracked/notes.txt"
expect_refused untracked "uncommitted files" --discard-ignored

git -C "$MAIN" config status.showUntrackedFiles no
expect_refused untracked "uncommitted files"
git -C "$MAIN" config --unset status.showUntrackedFiles

make_worktree ignored
merge ignored
mkdir "$TEST_ROOT/wt/ignored/var"
echo data >"$TEST_ROOT/wt/ignored/var/report.csv"
expect_refused ignored "ignored files"
grep -q "var/" "$TEST_ROOT/output" || fail "the ignored files are not listed"
expect_removed ignored --discard-ignored

# Compose projects are named for the directory in lower case.
make_worktree Serving
merge Serving
FAKE_INSTANCE=tpverify-serving expect_refused Serving "verify instance"
stack_project() { # of worktree $1
    printf 'tpstack-%s-%08x' "${1,,}" "$(printf '%s' "$UNIX_ROOT/wt/$1" | cksum | cut -d ' ' -f 1)"
}
FAKE_INSTANCE="$(stack_project Serving)" expect_refused Serving "throwaway stack"
FAKE_VOLUME="$(stack_project Serving)" expect_refused Serving "throwaway stack"
FAKE_DOCKER='[[ "$*" != "ps "*tpstack-* ]] || exit 1' expect_refused Serving "could not ask Docker for a throwaway stack"
FAKE_DOCKER='[[ "$*" != "volume "* ]] || exit 1' expect_refused Serving "could not ask Docker for a throwaway stack"
FAKE_DOCKER="exit 1" expect_refused Serving "could not ask Docker for a verify instance"
# Only the copy is left, in the real /tmp.
make_worktree Stackless
merge Stackless
copy="/tmp/$(stack_project Stackless)-$(id -u)"
mkdir "$copy"
expect_refused Stackless "throwaway stack"
rmdir "$copy"
expect_removed Stackless
expect_removed Serving

# Someone pushes to the branch after its commits were checked: their commit stays on origin.
make_worktree raced
merge raced
git -C "$TEST_ROOT/github" checkout --quiet raced
git -C "$TEST_ROOT/github" commit --quiet --allow-empty -m "pushed meanwhile"
if FAKE_DOCKER="git -C '$TEST_ROOT/github' push --quiet origin raced" run raced; then
    fail "raced: the deletion on origin was not refused"
fi
has_pushed raced || fail "raced: a commit pushed during the run was deleted"

make_worktree unreachable
merge unreachable
git -C "$MAIN" remote set-url origin "$TEST_ROOT/missing.git"
expect_refused unreachable "could not fetch origin"
git -C "$MAIN" remote set-url origin "$TEST_ROOT/origin.git"
# GitHub can delete a merged branch by itself; the local copy of origin's branch stays.
git -C "$TEST_ROOT/origin.git" update-ref -d refs/heads/unreachable
expect_removed unreachable

# From inside the worktree, with its own copy of the script and its path.
make_worktree own-copy
merge own-copy
(cd "$TEST_ROOT/wt/own-copy" && scripts/worktree-done "$UNIX_ROOT/wt/own-copy/") >/dev/null ||
    fail "the worktree's own copy did not remove it"
if has_worktree own-copy || has_local own-copy || has_pushed own-copy; then fail "own-copy remains"; fi

# Git stops before it changes anything.
make_worktree locked
merge locked
git -C "$MAIN" worktree lock "$TEST_ROOT/wt/locked"
expect_refused locked "Git did not remove $TEST_ROOT/wt/locked; its error is above. The branches were not touched."
grep -q "locked working tree" "$TEST_ROOT/output" || fail "locked: Git's error is not shown"
has_pushed locked || fail "locked: the refused run removed the pushed branch"
git -C "$MAIN" worktree unlock "$TEST_ROOT/wt/locked"
expect_removed locked

# The command that a run gave to finish a removal.
finish_command() { sed -n 's/^  cd /cd /p' "$TEST_ROOT/output"; }
# Git deletes the registration and fails, with the folder left or gone. The likely cause of a folder that is
# left differs: a program that works in it on Windows, files of another user on Linux.
for held in all nothing; do
    make_worktree "held-$held"
    merge "held-$held"
    folder="$TEST_ROOT/wt/held-$held"
    if FAKE_HELD="$held" run "held-$held"; then fail "held-$held: a removal that failed counts as done"; fi
    grep -q "Permission denied" "$TEST_ROOT/output" || fail "held-$held: Git's error is not shown"
    has_local "held-$held" && has_pushed "held-$held" || fail "held-$held: a branch is gone"
    grep -qxF "  the branch held-$held" "$TEST_ROOT/output" || fail "held-$held: the branch is not named"
    grep -qxF "  the branch held-$held on origin" "$TEST_ROOT/output" || fail "held-$held: origin's is not named"
    named=0
    grep -qxF "  the folder $folder" "$TEST_ROOT/output" || named=$?
    [ "$named" = "$([ "$held" = all ] && echo 0 || echo 1)" ] || fail "held-$held: $(cat "$TEST_ROOT/output")"
    if [ -z "$ON_WINDOWS" ]; then cause="files of another user"; else cause="a program still works in"; fi
    named=0
    grep -qF "Most likely" "$TEST_ROOT/output" && grep -qF "$cause" "$TEST_ROOT/output" || named=$?
    [ "$named" = "$([ "$held" = all ] && echo 0 || echo 1)" ] || fail "held-$held: cause: $(cat "$TEST_ROOT/output")"
    # A second run cannot finish it, and the command that the first one gives can.
    finish="$(finish_command)"
    if run "held-$held"; then fail "held-$held: a second run went on"; fi
    bash -c "$finish" >/dev/null 2>&1 || fail "held-$held: this does not finish it: $finish"
    if has_worktree "held-$held" || has_local "held-$held" || has_pushed "held-$held"; then
        fail "held-$held remains after: $finish"
    fi
done
# Someone pushes to the branch before the reader finishes: their commit stays on origin.
make_worktree held-raced
merge held-raced
if FAKE_HELD=all run held-raced; then fail "held-raced: a removal that failed counts as done"; fi
git -C "$TEST_ROOT/github" checkout --quiet held-raced
git -C "$TEST_ROOT/github" commit --quiet --allow-empty -m "pushed meanwhile"
git -C "$TEST_ROOT/github" push --quiet origin held-raced
if bash -c "$(finish_command)" >/dev/null 2>&1; then fail "held-raced: the deletion on origin was not refused"; fi
if has_local held-raced; then fail "held-raced: the command stopped before the push"; fi
has_pushed held-raced || fail "held-raced: a commit pushed meanwhile was deleted"
# GitHub has already deleted the branch. The folder can be gone too before the reader finishes.
make_worktree held-deleted
merge held-deleted
git -C "$TEST_ROOT/origin.git" update-ref -d refs/heads/held-deleted
if FAKE_HELD=all run held-deleted; then fail "held-deleted: a removal that failed counts as done"; fi
if grep -q "on origin" "$TEST_ROOT/output"; then fail "held-deleted: it names a branch that is not on origin"; fi
rm -r "$TEST_ROOT/wt/held-deleted"
bash -c "$(finish_command)" >/dev/null 2>&1 || fail "held-deleted: this does not finish it: $(finish_command)"
if has_local held-deleted; then fail "held-deleted: the local branch is still there"; fi

# Two worktrees with one directory name: which is meant?
make_worktree twin
merge twin
git -C "$MAIN" worktree add --quiet --no-track "$TEST_ROOT/wt2/twin" -b other-twin origin/main 2>/dev/null
expect_refused twin "several worktrees"
run "$UNIX_ROOT/wt2/twin" || fail "twin by path: $(cat "$TEST_ROOT/output")"
[ ! -d "$TEST_ROOT/wt2/twin" ] || fail "the twin named by its path is still there"
has_worktree twin || fail "the other twin was removed"

if run main; then fail "the main checkout was accepted"; fi
grep -qF "no worktree 'main'" "$TEST_ROOT/output" || fail "main: $(cat "$TEST_ROOT/output")"
git -C "$MAIN" worktree add --quiet --detach "$TEST_ROOT/wt/detached" 2>/dev/null
if run detached; then fail "a detached worktree was accepted"; fi
grep -qF "is on no branch" "$TEST_ROOT/output" || fail "detached: $(cat "$TEST_ROOT/output")"
has_worktree detached || fail "the detached worktree was removed"
# Main itself can be on a worktree while the main checkout is on something else.
git -C "$MAIN" checkout --quiet --detach
git -C "$MAIN" worktree add --quiet "$TEST_ROOT/wt/on-main" main 2>/dev/null
if run on-main; then fail "a worktree on main was accepted"; fi
grep -qF "is on main" "$TEST_ROOT/output" || fail "on-main: $(cat "$TEST_ROOT/output")"
has_pushed main || fail "origin/main was deleted"

# Set pid to a process that waits in directory $1. It ends by itself if nothing ends it.
work_in() {
    # A real command, so that its command line can be looked for.
    (cd "$1" && exec "$REAL_SLEEP" 60) >/dev/null 2>&1 &
    pid=$!
    waiting+=("$pid")
    wait_until "a process works in $1" works_in "$pid" "$(cd "$1" && pwd -P)"
}
works_in() { [ "$(readlink "/proc/$1/cwd")" = "$2" ] && [[ "$(tr '\0' ' ' <"/proc/$1/cmdline")" = "$REAL_SLEEP "* ]]; }
wait_until() { # $1 is true, which the command in the other arguments tells
    local what="$1" try
    shift
    for try in {1..200}; do
        if "$@" 2>/dev/null; then return; fi
        "$REAL_SLEEP" 0.05
    done
    fail "waited too long until $what"
}
end() {
    kill "$1"
    wait "$1" 2>/dev/null || true
}
# The last run was refused because of process $1, and lists it.
expect_listed() {
    grep -qE "^ *$1 " "$TEST_ROOT/output" || fail "process $1 is not listed: $(cat "$TEST_ROOT/output")"
}

make_worktree busy
merge busy
work_in "$TEST_ROOT/wt/busy"
expect_refused busy "processes above work in"
if [ -z "$ON_WINDOWS" ]; then
    grep -qF "$pid  $("$REAL_PS" -o lstart= -p "$pid")  $REAL_SLEEP 60" "$TEST_ROOT/output" ||
        fail "busy: no line with the id, start and command line: $(cat "$TEST_ROOT/output")"
    grep -qF "ps -ww -o args= -p <id>" "$TEST_ROOT/output" || fail "busy: no command that shows a whole command line"
    grep -qF "each with its id, its start and the start of its command line:" "$TEST_ROOT/output" ||
        fail "busy: the list is not explained"
else
    echo "SKIP: busy, the start of a process: the ps of Git Bash cannot give it"
fi
if grep -q "find:" "$TEST_ROOT/output"; then fail "busy: the errors of find are shown"; fi
has_pushed busy || fail "busy: the refused run removed the pushed branch"
grep -qxF "  cd $MAIN && scripts/worktree-done busy" "$TEST_ROOT/output" ||
    fail "busy: no command that leaves the worktree: $(cat "$TEST_ROOT/output")"
expect_refused busy "processes above work in" --discard-ignored
grep -qxF "  cd $MAIN && scripts/worktree-done busy --discard-ignored" "$TEST_ROOT/output" ||
    fail "busy: the command that leaves the worktree lost the option"
expect_listed "$pid"
# The ps of Git Bash refuses these options.
FAKE_PS="echo 'ps: unknown option -- o' >&2; exit 1" expect_refused busy "processes above work in"
grep -qxF "$pid  $REAL_SLEEP 60 " "$TEST_ROOT/output" ||
    fail "busy: no line with the id and command line: $(cat "$TEST_ROOT/output")"
grep -qF "each with its id and the start of its command line:" "$TEST_ROOT/output" || fail "busy: wrong columns"
whole="$(sed -n 's/^  tr /tr /p' "$TEST_ROOT/output")"
[ "$(bash -c "${whole/<id>/$pid}")" = "$REAL_SLEEP 60 " ] || fail "busy: this shows no command line: $whole"
end "$pid"
expect_removed busy
if grep -q "find:" "$TEST_ROOT/output"; then fail "busy: the errors of find are shown"; fi

make_worktree busy-below
merge busy-below
# Git does not list an empty folder, so the worktree counts as clean.
mkdir -p "$TEST_ROOT/wt/busy-below/docs/guides"
work_in "$TEST_ROOT/wt/busy-below/docs/guides"
expect_refused busy-below "processes above work in"
expect_listed "$pid"
has_pushed busy-below || fail "busy-below: the refused run removed the pushed branch"
end "$pid"
expect_removed busy-below

make_worktree linked
merge linked
if symlink "$TEST_ROOT/wt/linked" "$TEST_ROOT/link" "linked"; then
    work_in "$TEST_ROOT/link"
    expect_refused linked "processes above work in"
    expect_listed "$pid"
    has_pushed linked || fail "linked: the refused run removed the pushed branch"
    end "$pid"
fi
expect_removed linked

# The shell that calls the script is in the worktree, and goes on after the refusal.
make_worktree calling
merge calling
bash -c '
    cd "$1/wt/calling"
    if "$1/main/scripts/worktree-done" calling >"$1/output" 2>&1; then exit 3; fi
    echo $$ >"$1/caller"
    pwd -P >"$1/directory" || exit 4
    cd "$1/main" && scripts/worktree-done calling >"$1/output-after" 2>&1
' caller "$TEST_ROOT" || fail "calling: exit $?: $(cat "$TEST_ROOT/output" "$TEST_ROOT/output-after")"
expect_listed "$(cat "$TEST_ROOT/caller")"
[ "$(cat "$TEST_ROOT/directory")" = "$UNIX_ROOT/wt/calling" ] || fail "calling: the shell lost its directory"
if has_worktree calling || has_local calling || has_pushed calling; then fail "calling remains"; fi

# The shell stays in the worktree while its command works in the main checkout.
make_worktree around
merge around
bash -c 'cd "$1/wt/around"; (cd "$1/main" && echo "$BASHPID" >"$1/command" && exec "$2" 60); :' \
    around "$TEST_ROOT" "$REAL_SLEEP" >/dev/null 2>&1 &
shell=$!
waiting+=("$shell")
wait_until "the command runs" test -s "$TEST_ROOT/command"
command="$(cat "$TEST_ROOT/command")"
waiting+=("$command")
expect_refused around "processes above work in"
expect_listed "$shell"
kill "$command"
wait "$shell" 2>/dev/null || true
expect_removed around

# A process in a directory whose name only starts with the worktree's.
make_worktree near
make_worktree near-two
merge near
work_in "$TEST_ROOT/wt/near-two"
expect_removed near
end "$pid"

# Git accepts this name for a directory and not for a branch.
odd="$TEST_ROOT/wt/odd [x]"
git -C "$MAIN" worktree add --quiet --no-track "$odd" -b odd origin/main 2>/dev/null
mkdir "$odd/below"
for directory in "$odd" "$odd/below"; do
    work_in "$directory"
    if run "odd [x]"; then fail "odd [x] was removed while a process works in $directory"; fi
    expect_listed "$pid"
    [ -d "$odd" ] && has_local odd || fail "odd [x]: the refused run removed something"
    end "$pid"
done
run "odd [x]" || fail "odd [x]: $(cat "$TEST_ROOT/output")"
if [ -d "$odd" ] || has_local odd; then fail "odd [x] remains"; fi

# The process ends after the script found it and before its command line is read.
make_worktree ending
merge ending
work_in "$TEST_ROOT/wt/ending"
FAKE_PS="kill $pid; while readlink /proc/$pid/cwd; do :; done >/dev/null" expect_removed ending

status=0
run || status=$?
[ "$status" -eq 2 ] || fail "no argument exits $status, not 2"

echo "worktree-done checks passed"
