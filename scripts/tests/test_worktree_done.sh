#!/usr/bin/env bash
# Behavior checks for scripts/worktree-done. Runs with Bash, real git repositories in a temporary
# directory, a git wrapper that can fail a fetch, and fake docker and sleep; it never contacts GitHub
# or a Docker daemon.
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
# The first fetch fails while FAKE_COLLISION is set, as when two fetches lock one ref.
export REAL_GIT COLLIDED="$TEST_ROOT/collided"
REAL_GIT="$(command -v git)"
cat >"$TEST_ROOT/bin/git" <<'FAKE'
#!/usr/bin/env bash
if [ "$1" = fetch ] && [ -n "${FAKE_COLLISION:-}" ] && [ ! -e "$COLLIDED" ]; then
    touch "$COLLIDED"
    exit 1
fi
exec "$REAL_GIT" "$@"
FAKE
printf '#!/usr/bin/env bash\n' >"$TEST_ROOT/bin/sleep"
chmod +x "$TEST_ROOT"/bin/*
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
    printf 'tpstack-%s-%08x' "${1,,}" "$(printf '%s' "$TEST_ROOT/wt/$1" | cksum | cut -d ' ' -f 1)"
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
trap 'rm -rf "$TEST_ROOT" "$copy"' EXIT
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
(cd "$TEST_ROOT/wt/own-copy" && scripts/worktree-done "$TEST_ROOT/wt/own-copy/") >/dev/null ||
    fail "the worktree's own copy did not remove it"
if has_worktree own-copy || has_local own-copy || has_pushed own-copy; then fail "own-copy remains"; fi

# Two worktrees with one directory name: which is meant?
make_worktree twin
merge twin
git -C "$MAIN" worktree add --quiet --no-track "$TEST_ROOT/wt2/twin" -b other-twin origin/main 2>/dev/null
expect_refused twin "several worktrees"
run "$TEST_ROOT/wt2/twin" || fail "twin by path: $(cat "$TEST_ROOT/output")"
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

status=0
run || status=$?
[ "$status" -eq 2 ] || fail "no argument exits $status, not 2"

echo "worktree-done checks passed"
