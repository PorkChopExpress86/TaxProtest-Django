#!/usr/bin/env bash
# Behavior checks for scripts/shuffled-tests, on a small checkout and with fake python3 and python.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/shuffled-tests"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
TEST_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

repo="$TEST_ROOT/repo"
mkdir -p "$repo/scripts" "$repo/app/tests"
cp "$SCRIPT" "$repo/scripts/shuffled-tests"
touch "$repo/app/tests.py" "$repo/app/models.py" "$repo/app/tests/"{test_a,test_b,test_c,view_tests,helpers,test_ignored}.py
echo "test_ignored.py" >"$repo/.gitignore"
git init -q "$repo"

# Three computers: python3 works, python3 is the Microsoft Store link of Windows, and no Python 3 at all.
REAL_PYTHON="$(command -v "$PYTHON")"
export REAL_PYTHON
fake() { # makes command $1 with the script $2
    mkdir -p "$(dirname "$TEST_ROOT/$1")"
    printf '#!/usr/bin/env bash\n%s\n' "$2" >"$TEST_ROOT/$1"
    chmod +x "$TEST_ROOT/$1"
}
# shellcheck disable=SC2016  # the fakes expand it
fake linux/python3 'exec "$REAL_PYTHON" "$@"'
fake linux/python 'exit 49'
fake windows/python3 'echo "Python was not found" >&2; exit 49'
# shellcheck disable=SC2016
fake windows/python 'exec "$REAL_PYTHON" "$@"'
fake none/python3 'exit 49'
fake none/python 'exit 49'

shuffled() { PATH="$TEST_ROOT/$1:$PATH" "$repo/scripts/shuffled-tests" "$2" >"$TEST_ROOT/$1.out" 2>"$TEST_ROOT/$1.err"; }

# The order of seed 1 is written out, so that every system must print the same bytes.
printf '%s\n' app/tests/test_a.py app/tests/test_b.py app/tests.py app/tests/view_tests.py app/tests/test_c.py >"$TEST_ROOT/expected"
for computer in linux windows; do
    shuffled "$computer" 1 || fail "$computer: exit $?: $(cat "$TEST_ROOT/$computer.err")"
    cmp "$TEST_ROOT/expected" "$TEST_ROOT/$computer.out" ||
        fail "$computer: another list: $(od -c "$TEST_ROOT/$computer.out")"
done
shuffled linux 2 || fail "seed 2 failed"
if cmp -s "$TEST_ROOT/expected" "$TEST_ROOT/linux.out"; then fail "another seed gives the same order"; fi
[ "$(sort "$TEST_ROOT/linux.out")" = "$(sort "$TEST_ROOT/expected")" ] || fail "another seed gives other files"

if shuffled none 1; then fail "it went on without Python 3"; fi
grep -qxF "scripts/shuffled-tests: neither python3 nor python runs Python 3" "$TEST_ROOT/none.err" ||
    fail "it does not say that Python 3 is missing: $(cat "$TEST_ROOT/none.err")"
[ ! -s "$TEST_ROOT/none.out" ] || fail "it printed a list without Python 3"

echo "shuffled-tests checks passed"
