# Sourced by the tests that also run in Git Bash on Windows. It changes nothing on Linux.
# shellcheck shell=bash

# On Windows, Python is "python", and "python3" can be a Microsoft Store link that only prints a message.
# shellcheck disable=SC2034  # the tests use it
PYTHON=python3
if ! python3 -c "" &>/dev/null; then PYTHON=python; fi

ON_WINDOWS=""
if command -v cygpath >/dev/null; then ON_WINDOWS=1; fi

# Path $1 as Git prints it: C:/... on Windows. Not for PATH, which the colon would split.
as_git_prints() { if [ -n "$ON_WINDOWS" ]; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }

# Make a symbolic link, as `ln -s` does. In Git Bash that copies its target unless told otherwise.
# Returns 1 where Windows refuses a real one, which needs Developer Mode; $3 is the case that is skipped then.
symlink() {
    if MSYS=winsymlinks:nativestrict ln -s "$1" "$2" 2>/dev/null && [ -L "$2" ]; then return; fi
    [ -n "$ON_WINDOWS" ] || { echo "FAIL: cannot make a symbolic link" >&2; exit 1; }
    rm -rf "$2"
    echo "SKIP: $3: Windows makes no symbolic link here; turn on Developer Mode"
    return 1
}

need_jq() {
    command -v jq >/dev/null || { echo "FAIL: this test needs jq; install it and run the test again" >&2; exit 1; }
}
