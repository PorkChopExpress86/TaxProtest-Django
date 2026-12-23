#!/usr/bin/env bash
# Behavior checks for scripts/worktree-done. Runs with Bash, real git repositories in a temporary
# directory, and a fake docker executable; it never contacts GitHub or a Docker daemon.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/worktree-done"
TEST_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig" GIT_CONFIG_NOSYSTEM=1
git config --global user.name test
git config --global user.email test@example.invalid
git config --global init.defaultBranch main

# The fake docker knows the verify instance of the project in FAKE_INSTANCE.
mkdir -p "$TEST_ROOT/bin"
cat >"$TEST_ROOT/bin/docker" <<'FAKE'
#!/usr/bin/env bash
case "$*" in
    "ps -aq --filter label=com.docker.compose.project=${FAKE_INSTANCE:-none}") echo 0123456789ab ;;
    "ps -aq --filter "*) ;;
    *) exit 1 ;;
esac
FAKE
chmod +x "$TEST_ROOT/bin/docker"
export PATH="$TEST_ROOT/bin:$PATH"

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
expect_removed Serving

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
(cd "$TEST_ROOT/wt/own-copy" && scripts/worktree-done "$TEST_ROOT/wt/own-copy/") >/dev/null ||
    fail "the worktree's own copy did not remove it"
if has_worktree own-copy || has_local own-copy || has_pushed own-copy; then fail "own-copy remains"; fi

if run main; then fail "the main checkout was accepted"; fi
grep -qF "no worktree 'main'" "$TEST_ROOT/output" || fail "main: $(cat "$TEST_ROOT/output")"
git -C "$MAIN" worktree add --quiet --detach "$TEST_ROOT/wt/detached" 2>/dev/null
if run detached; then fail "a detached worktree was accepted"; fi
grep -qF "is on no branch" "$TEST_ROOT/output" || fail "detached: $(cat "$TEST_ROOT/output")"
has_worktree detached || fail "the detached worktree was removed"
status=0
run || status=$?
[ "$status" -eq 2 ] || fail "no argument exits $status, not 2"

echo "worktree-done checks passed"
