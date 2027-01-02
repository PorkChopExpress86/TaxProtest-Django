#!/usr/bin/env bash
# Behavior checks for scripts/mutants.py, on a small checkout whose "tests" are a shell script.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/mutants.py"
# shellcheck source=scripts/tests/windows.sh
source "$(dirname "${BASH_SOURCE[0]}")/windows.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

repo="$TEST_ROOT/repo"
export TMPDIR="$TEST_ROOT/tmp"
mkdir -p "$repo/scripts" "$TMPDIR"
cp "$SCRIPT" "$repo/scripts/mutants.py"
printf 'limit = 5\nunit = "days"\nmode = "on"\n' >"$repo/code.py"
echo "ignored.txt" >"$repo/.gitignore"
echo "old" >"$repo/deleted.txt"
echo "secret" >"$repo/ignored.txt"
# Fails when the limit changes, breaks when the mode does, and never looks at the unit.
cat >"$repo/tests.sh" <<'FAKE'
[ ! -e ignored.txt ] || { echo "an ignored file was copied"; exit 3; }
grep -q '^mode = "on"$' code.py || { echo "cannot start"; exit 4; }
grep -q '^limit = 5$' code.py || { echo "FAILED tests::limit"; exit 1; }
FAKE
git init -q "$repo"
git -C "$repo" add .
git -C "$repo" -c user.name=t -c user.email=t@example.invalid commit -q -m one
rm "$repo/deleted.txt"

LIMIT=$'[limit]\nfile = "code.py"\nold = "limit = 5"\nnew = "limit = 6"\n'
UNIT=$'[unit]\nfile = "code.py"\nold = "days"\nnew = "weeks"\n'
MODE=$'[mode]\nfile = "code.py"\nold = \'"on"\'\nnew = \'"off"\'\n'

# Run mutants.py on the TOML in $1 with the command that follows; sets output and status.
mutants() {
    status=0
    output="$(printf '%s' "$1" | "$PYTHON" "$repo/scripts/mutants.py" - "${@:2}" 2>&1)" || status=$?
    [ -z "$(ls -A "$TMPDIR")" ] || fail "copies were left behind: $(ls "$TMPDIR")"
}

before="$(cat "$repo/code.py")"
mutants "$LIMIT" bash tests.sh
[ "$status" = 0 ] || fail "a caught mutant exited $status: $output"
[[ "$output" == *"caught    limit"*"FAILED tests::limit"*"1 of 1 mutants caught"* ]] ||
    fail "the test that caught it was not named: $output"

# Django and Compose also exit 1 when they cannot start, and then no test ran.
mutants "$LIMIT" bash -c 'bash tests.sh >/dev/null || { echo "Traceback: cannot start"; exit 1; }'
[ "$status" = 1 ] || fail "a mutant that no test caught exited $status"
[[ "$output" == *"UNCLEAR   limit (exit 1)"*"cannot start"*"0 of 1 mutants caught"* ]] ||
    fail "a crash was counted as a catch: $output"

# An edit made while the first command runs reaches no later copy.
# shellcheck disable=SC2016
MUTANTS_JOBS=1 mutants "$LIMIT${LIMIT/limit]/again]}" bash -c \
    'echo "limit = 7" >"$1"; bash tests.sh' - "../../../repo/code.py"
[[ "$output" == *"2 of 2 mutants caught"* ]] || fail "a later copy held the edit: $output"
printf '%s\n' "$before" >"$repo/code.py"

# Every form in which a test names its failure counts, and a captured log line does not.
for line in "FAILED tests::limit" "ERROR tests::limit" "SUBFAILED(i=1) tests::limit" "FAIL: limit"; do
    # shellcheck disable=SC2016
    mutants "$LIMIT" bash -c 'bash tests.sh >/dev/null || { echo "$1"; exit 1; }' - "$line"
    [ "$status" = 0 ] || fail "'$line' was not counted as a catch: $output"
done
mutants "$LIMIT" bash -c 'bash tests.sh >/dev/null || { echo "ERROR    root:app.py:6 down"; exit 1; }'
[[ "$output" == *"UNCLEAR   limit (exit 1)"* ]] || fail "a log line was counted as a catch: $output"

mutants "$LIMIT$UNIT" bash tests.sh
[ "$status" = 1 ] || fail "a surviving mutant exited $status"
[[ "$output" == *"SURVIVED  unit"*"1 of 2 mutants caught"* ]] || fail "unclear survivor: $output"

mutants "$MODE" bash tests.sh
[ "$status" = 1 ] || fail "an unclear mutant exited $status"
[[ "$output" == *"UNCLEAR   mode (exit 4)"*"cannot start"* ]] || fail "unclear breakage: $output"
[ "$(cat "$repo/code.py")" = "$before" ] || fail "the checkout itself was changed"

mutants "$LIMIT" bash -c 'echo "already red"; exit 1'
[ "$status" = 2 ] || fail "tests that fail without a mutant exited $status"
[[ "$output" == *"without any mutant"*"already red"* && "$output" != *"caught  "* ]] ||
    fail "failing tests were counted as a catch: $output"

# Mutants that would prove nothing are refused before anything runs.
refused() {
    mutants "$2" bash -c 'echo ran; exit 1'
    [ "$status" = 2 ] || fail "$1 exited $status: $output"
    [[ "$output" == *"$3"* && "$output" != *ran* ]] || fail "$1 was not refused clearly: $output"
}
refused "a missing text" "${LIMIT/limit = 5/limit = 9}" "limit: old occurs 0 times in code.py"
refused "a repeated text" $'[a]\nfile = "code.py"\nold = " = "\nnew = ""\n' "a: old occurs 3 times"
refused "an unchanged text" "${LIMIT/limit = 6/limit = 5}" "limit: old and new are the same"
refused "a syntax error" "${LIMIT/limit = 6/limit = }" "limit: leaves code.py with a syntax error"
paths=(none.py ignored.txt deleted.txt ../repo/code.py "$repo/code.py")
if symlink "$repo/code.py" "$repo/link.py" "a mutant of a link"; then paths+=(link.py); fi
for path in "${paths[@]}"; do
    refused "the path $path" "${LIMIT/code.py/$path}" "limit: $path is not the path of a checkout file"
done
[ "$(cat "$repo/code.py")" = "$before" ] || fail "a refused mutant changed the checkout"
refused "an unknown key" "${LIMIT}count = 2"$'\n' "limit: needs file, old and new"
refused "an empty list" "" "no mutants given"

# By its full path a script would test the checkout and not the copy, so nothing would be caught.
mutants "$LIMIT" bash "$repo/tests.sh"
[ "$status" = 2 ] || fail "a command that names the checkout exited $status: $output"
[[ "$output" == *"it runs in a copy: use paths from the root"* ]] || fail "unclear: $output"
rm -f "$repo/link.py"
mutants "$LIMIT" bash -c 'bash tests.sh' - "$repo-other/tests.sh"
[ "$status" = 0 ] || fail "a command that names another directory exited $status: $output"
if [ -n "$ON_WINDOWS" ]; then
    # The other ways to write its path, inside a text because Git Bash rewrites an argument that is a path.
    full="$(cygpath -m "$repo")"
    unix="/${full:0:1}${full:2}"
    for path in "$full" "${full//\//\\}" "$unix" "${full,,}" "${unix,,}"; do
        mutants "$LIMIT" bash -c "bash tests.sh; : '$path/tests.sh'"
        [ "$status" = 2 ] || fail "a command that names $path exited $status: $output"
        [[ "$output" == *"it runs in a copy: use paths from the root"* ]] || fail "unclear: $output"
    done
fi

# A script is a command too, and its arguments reach it as they are.
printf '#!/usr/bin/env bash\necho "arguments: $*"\nexec bash tests.sh\n' >"$repo/run-tests"
chmod +x "$repo/run-tests"
# shellcheck disable=SC2016
mutants "$MODE" ./run-tests '*.py' '{a,b}' "it's" '$HOME' 'a  "b"'
[[ "$output" == *$'\n    arguments: *.py {a,b} it\'s $HOME a  "b"\n'* ]] || fail "changed arguments: $output"
rm "$repo/run-tests"

# A mutant of the program that starts the tests breaks only what they test, not their own run: an unchanged copy
# of the program starts them. This one works on the folder above its own, as scripts/dc does.
mkdir "$repo/sub"
cat >"$repo/sub/start" <<'FAKE'
#!/usr/bin/env bash
cd "$(dirname "${BASH_SOURCE[0]}")/.."
echo "arguments: $*"
[ -z "$(find . -name 'unchanged*')" ] || echo "extra: $(find . -name 'unchanged*' | sort | tr '\n' ' ')"
status=0
bash check.sh || status=$?
# a remark
exit "$status"
FAKE
chmod +x "$repo/sub/start"
cat >"$repo/check.sh" <<'FAKE'
grep -q '^exit "$status"$' sub/start || { echo "FAIL: the exit code is lost"; exit 1; }
grep -q '^limit = 5$' code.py || { echo "FAILED tests::limit"; exit 1; }
FAKE
LOST=$'[lost]\nfile = "sub/start"\nold = \'exit "$status"\'\nnew = "exit 0"\n'
NEVER=$'[never]\nfile = "sub/start"\nold = "bash check.sh"\nnew = "exit 9"\n'
REMARK=$'[remark]\nfile = "sub/start"\nold = "a remark"\nnew = "another"\n'
for start in sub/start ./sub/start "timeout 60 sub/start" "bash sub/start" "env A=b ./sub/start"; do
    # shellcheck disable=SC2086
    mutants "$LOST" $start '*.py' "it's" 'a  "b"'
    [ "$status" = 0 ] || fail "a mutant of the program in '$start' exited $status: $output"
    [[ "$output" == *"caught    lost"*"FAIL: the exit code is lost"*"1 of 1 mutants caught"* ]] ||
        fail "a mutant of the program in '$start' was not caught by the test: $output"
    [[ "$output" == *"the command starts an unchanged copy of sub/start"* ]] || fail "'$start' does not say so: $output"
done
mutants "$LOST" find . -maxdepth 0 -exec sub/start {} +
[[ "$output" == *"caught    lost"* ]] || fail "a script behind -exec is not found: $output"
# It still runs the tests when its mutant would not, and only a test that reads the file can catch one.
mutants "$NEVER$REMARK$LIMIT" sub/start '*.py' "it's" 'a  "b"'
[ "$status" = 1 ] || fail "a mutant of the program that no test notices exited $status: $output"
[[ "$output" == *"SURVIVED  never"*"SURVIVED  remark"*"caught    limit"*"1 of 3 mutants caught"* ]] ||
    fail "the mutants of a program are not told apart: $output"
# The copy without a mutant starts the same way, and the arguments arrive as they are.
sed -i 's/^status=0$/echo "no test"; exit 7/' "$repo/sub/start"
mutants "$REMARK" sub/start '*.py' "it's" 'a  "b"'
[ "$status" = 2 ] || fail "a program that fails without a mutant exited $status: $output"
[[ "$output" == *$'\n    arguments: *.py it\'s a  "b"\n    extra: ./sub/unchanged-start \n'* ]] ||
    fail "the copy without a mutant is not started like the others: $output"
# A file of the checkout is never written over.
echo "mine" >"$repo/sub/unchanged-start"
mutants "$REMARK" ./sub/start
[[ "$output" == *"extra: ./sub/unchanged-start ./sub/unchanged-unchanged-start "* ]] || fail "one name for two files: $output"
rm "$repo/sub/unchanged-start"
# Without a mutant of the program, nothing is added. A file that the program works on is no program.
mutants "$LIMIT" sub/start
[[ "$output" == *$'\n    arguments: \n    no test'* && "$output" != *unchanged* ]] || fail "a program was added: $output"
for command in "sub/start code.py" "true code.py"; do
    # shellcheck disable=SC2086
    mutants "$LIMIT" $command
    [[ "$output" != *unchanged* ]] || fail "code.py counts as the program in '$command': $output"
done
if symlink "$TEST_ROOT/tmp" "$repo/folder" "a link to a folder in the command"; then
    mutants "$LIMIT" true folder
    [[ "$output" == *"SURVIVED  limit"* ]] || fail "a link to a folder stops the run: $output"
    rm "$repo/folder"
fi
# Nor is one that follows a text or a module, or one that only has the name of a program on PATH.
for command in "bash -c" "bash -ec" "bash -ce" "true -m" "true -Bm"; do
    # shellcheck disable=SC2086
    mutants "$REMARK" $command : sub/start
    [[ "$output" == *"SURVIVED  remark"* && "$output" != *unchanged* ]] ||
        fail "an argument of '$command' counts as the program: $output"
done
cp "$repo/sub/start" "$repo/true"
mutants "${REMARK/sub\/start/true}" true
[[ "$output" == *"SURVIVED  remark"* && "$output" != *unchanged* ]] || fail "a file counts as the program on PATH: $output"
rm -r "$repo/sub" "$repo/check.sh" "$repo/true"

# A mutated file keeps its line ends, and a mutant's line breaks stand for them.
printf 'a = 1\r\nb = 2\r\n' >"$repo/crlf.py"
printf 'a = 1\nb = 2\n' >"$repo/lf.py"
for file in crlf lf; do
    # shellcheck disable=SC2016
    mutants "[lines]"$'\n'"file = \"$file.py\""$'\nold = "1\\nb"\nnew = "3\\nc"\n' bash -c \
        'if grep -q "a = 3" "$1"; then od -An -c "$1"; echo "FAIL: x"; exit 4; fi' - "$file.py"
    end='\n'
    [ "$file" = lf ] || end='\r\n'
    [[ "$(tr -d ' ' <<<"$output")" == *"a=3${end}c=2${end}"* ]] || fail "$file.py lost its line ends: $output"
done
rm "$repo/crlf.py" "$repo/lf.py"

# An unpacked archive of the repository is no checkout: nothing says which files belong to it.
mkdir -p "$TEST_ROOT/archive/scripts"
cp "$SCRIPT" "$TEST_ROOT/archive/scripts/"
cp "$repo/code.py" "$TEST_ROOT/archive/"
status=0
output="$(printf '%s' "$LIMIT" | GIT_CEILING_DIRECTORIES="$TEST_ROOT" \
    "$PYTHON" "$TEST_ROOT/archive/scripts/mutants.py" - true 2>&1)" || status=$?
[ "$status" = 2 ] || fail "an unpacked archive exited $status: $output"
[[ "$output" == *"cannot list the files of"* ]] || fail "unclear: $output"

# A run that is ended at once cannot remove its copies. The next run does, once nothing uses them.
printf '%s' "$LIMIT" >"$TEST_ROOT/limit.toml"
wait_until() {
    for _ in $(seq 300); do
        if "${@:2}"; then return; fi
        sleep 0.1
    done
    fail "waited in vain until $1"
}
# A program that the run under test starts, and that goes on until the file $TEST_ROOT/$1 is gone.
# shellcheck disable=SC2016
WAITS='echo "$$" >>"$1.pids"; while [ -e "$1" ]; do sleep 0.1; done'
# Start a run whose commands go on until $TEST_ROOT/$1 is gone; sets run, and left to its directory.
start_run() {
    touch "$TEST_ROOT/$1"
    "$PYTHON" "$repo/scripts/mutants.py" "$TEST_ROOT/limit.toml" \
        bash -c "$WAITS; bash tests.sh" - "$TEST_ROOT/$1" >"$TEST_ROOT/$1.out" 2>&1 &
    run=$!
    wait_until "the commands of $1 run" started "$1"
    left="$(find "$TMPDIR" -maxdepth 1 -name 'mutants-*' -type d -newer "$TEST_ROOT/$1")"
    [ -d "$left" ] && [ -e "$left.mark" ] || fail "the run $1 has no directory with a mark: $(ls "$TMPDIR")"
}
started() { [ "$(wc -l 2>/dev/null <"$TEST_ROOT/$1.pids")" = 2 ]; }
# One run with the usual result, whatever it finds from others, which it never waits for; sets output and status.
next_run() {
    status=0
    output="$(timeout 60 "$PYTHON" "$repo/scripts/mutants.py" "$TEST_ROOT/limit.toml" bash tests.sh 2>&1)" || status=$?
    [ "$status" = 0 ] || fail "$1: a later run exited $status: $output"
    [[ "$output" == *"1 of 1 mutants caught"* ]] || fail "$1: a later run gave another result: $output"
}
kept() {
    [ -e "$left.mark" ] && [ -e "$left/unchanged/tests.sh" ] && [ -e "$left/mutant-0/tests.sh" ] ||
        fail "$1 lost its copies: $(ls -R "$TMPDIR")"
}

start_run alive
next_run "beside a run that goes on"
kept "a run that goes on"
rm "$TEST_ROOT/alive"
wait "$run" || fail "a run was disturbed by a later one: $(cat "$TEST_ROOT/alive.out")"

start_run killed
# The kill of Git Bash would end the commands too.
if [ -n "$ON_WINDOWS" ]; then
    taskkill //F //PID "$(cat "/proc/$run/winpid")" >/dev/null
else
    kill -9 "$run"
fi
wait "$run" 2>/dev/null || true
next_run "after a killed run whose commands go on"
kept "a killed run whose commands go on"
rm "$TEST_ROOT/killed"
# A command ends a moment after it saw that the file is gone.
while read -r pid; do
    # shellcheck disable=SC2016
    wait_until "the commands of the killed run end" bash -c '! kill -0 "$1" 2>/dev/null' - "$pid"
done <"$TEST_ROOT/killed.pids"
next_run "after a killed run"
name="$(basename "$left")"
[[ "$output" == *"removed "*"$name, copies of a run that was ended"* ]] || fail "did not say what it removed: $output"
[ -z "$(ls -A "$TMPDIR")" ] || fail "the copies of a killed run were left: $(ls "$TMPDIR")"

# Before its first command starts, only Python holds the mark. This file makes the copying wait.
mkdir "$TEST_ROOT/slow"
cat >"$TEST_ROOT/slow/sitecustomize.py" <<'FAKE'
import os, shutil, time
copy2 = shutil.copy2
def slow(*args, **options):
    while os.path.exists(os.environ["COPY_WAITS"]):
        time.sleep(0.1)
    return copy2(*args, **options)
shutil.copy2 = slow
FAKE
touch "$TEST_ROOT/copying"
COPY_WAITS="$(as_git_prints "$TEST_ROOT/copying")" PYTHONPATH="$(as_git_prints "$TEST_ROOT/slow")" \
    "$PYTHON" "$repo/scripts/mutants.py" "$TEST_ROOT/limit.toml" bash tests.sh >"$TEST_ROOT/copying.out" 2>&1 &
run=$!
has_copies() { [ -n "$(find "$TMPDIR" -name unchanged)" ]; }
wait_until "a run makes its copies" has_copies
next_run "beside a run that makes its copies"
has_copies || fail "a run lost the copies that it was making"
rm "$TEST_ROOT/copying"
wait "$run" || fail "a run that made its copies was disturbed: $(cat "$TEST_ROOT/copying.out")"
[ -z "$(ls -A "$TMPDIR")" ] || fail "copies were left behind: $(ls "$TMPDIR")"

# A run keeps its mark while it removes its own copies, in case it is ended meanwhile. This file makes that wait.
mkdir "$TEST_ROOT/removal"
cat >"$TEST_ROOT/removal/sitecustomize.py" <<'FAKE'
import os, tempfile, time
cleanup = tempfile.TemporaryDirectory.cleanup
def slow(self):
    open(os.environ["REMOVAL_WAITS"] + ".reached", "w").close()
    while os.path.exists(os.environ["REMOVAL_WAITS"]):
        time.sleep(0.1)
    cleanup(self)
tempfile.TemporaryDirectory.cleanup = slow
FAKE
touch "$TEST_ROOT/removing"
REMOVAL_WAITS="$(as_git_prints "$TEST_ROOT/removing")" PYTHONPATH="$(as_git_prints "$TEST_ROOT/removal")" \
    start_run ending
rm "$TEST_ROOT/ending"
wait_until "a run removes its copies" test -e "$TEST_ROOT/removing.reached"
next_run "beside a run that removes its copies"
kept "a run that removes its copies"
rm "$TEST_ROOT/removing"
wait "$run" || fail "a run that removed its copies was disturbed: $(cat "$TEST_ROOT/ending.out")"
[ -z "$(ls -A "$TMPDIR")" ] || fail "copies were left behind: $(ls "$TMPDIR")"

# A mark alone is left when a run ends between the two removals. There are no copies to report.
touch "$TMPDIR/mutants-gone.mark"
next_run "beside a mark without a directory"
[ -z "$(ls -A "$TMPDIR")" ] || fail "a mark without a directory was left: $(ls "$TMPDIR")"
[[ "$output" != *"copies of a run that was ended"* ]] || fail "reported copies that were not there: $output"

# Without a mark it can be another program's directory.
mkdir "$TMPDIR/mutants-notes"
touch "$TMPDIR/mutants-notes/mine"
next_run "beside a directory without a mark"
[ -e "$TMPDIR/mutants-notes/mine" ] || fail "a directory without a mark was removed"
rm -r "$TMPDIR/mutants-notes"

# What a link in the directory's place points to stays as it is.
mkdir "$TEST_ROOT/elsewhere"
touch "$TEST_ROOT/elsewhere/mine"
links=()
if symlink "$TEST_ROOT/elsewhere" "$TMPDIR/mutants-link" "a link in place of the copies"; then links+=(link); fi
if [ -n "$ON_WINDOWS" ]; then
    cmd //c mklink //J "$(cygpath -w "$TMPDIR/mutants-junction")" "$(cygpath -w "$TEST_ROOT/elsewhere")" >/dev/null
    links+=(junction)
fi
for link in "${links[@]}"; do
    touch "$TMPDIR/mutants-$link.mark"
    next_run "beside a $link"
    [ -e "$TEST_ROOT/elsewhere/mine" ] || fail "the target of a $link was emptied"
    # Not recursive, so that it cannot reach the target either.
    rm -f "$TMPDIR/mutants-$link.mark"
    rm -f "$TMPDIR/mutants-$link" 2>/dev/null || rmdir "$TMPDIR/mutants-$link"
done

# What cannot be removed yet keeps its mark, so that a later run tries again.
stuck="$TMPDIR/mutants-stuck"
mkdir -p "$stuck/mutant-0/folder"
touch "$stuck/mutant-0/folder/file" "$stuck.mark"
chmod 444 "$stuck/mutant-0/folder/file"
chmod 500 "$stuck/mutant-0/folder"
next_run "beside a directory that cannot be removed"
[ -e "$stuck/mutant-0/folder/file" ] || fail "this test needs a user who cannot remove the file"
[ -e "$stuck.mark" ] || fail "what is left of a directory has lost its mark"
[[ "$output" == *"could not remove all of "*"mutants-stuck, copies of a run that was ended"* ]] ||
    fail "did not name what is left: $output"
chmod 700 "$stuck/mutant-0/folder"
chmod 600 "$stuck/mutant-0/folder/file"
next_run "once the directory can be removed"
[ -z "$(ls -A "$TMPDIR")" ] || fail "a directory was not removed the second time: $(ls "$TMPDIR")"

# Runs that start together find the same marks.
for number in 1 2 3; do
    mkdir -p "$TMPDIR/mutants-left$number/"{unchanged,mutant-0}/{a,b,c}/{d,e,f}
    touch "$TMPDIR/mutants-left$number.mark"
done
runs=()
for number in 1 2 3 4; do
    (next_run "start $number of four" && ! grep -q Traceback <<<"$output") &
    runs+=($!)
done
for run in "${runs[@]}"; do wait "$run" || fail "runs that started together disturbed each other"; done
[ -z "$(ls -A "$TMPDIR")" ] || fail "runs that started together left: $(ls "$TMPDIR")"

if [ -n "$ON_WINDOWS" ]; then
    echo "SKIP: a stopped run: kill ends Python on Windows before it can stop its commands and remove its copies"
    echo "All mutants checks passed."
    exit
fi

# A stopped run stops its commands, with a signal they can act on, and removes its copies.
printf '%s' "$LIMIT$UNIT" >"$TEST_ROOT/mutants.toml"
# shellcheck disable=SC2016
MUTANTS_JOBS=2 "$PYTHON" "$repo/scripts/mutants.py" "$TEST_ROOT/mutants.toml" bash -c \
    'trap "echo stopped >>'"$TEST_ROOT"'/log; kill \$!; exit 143" TERM
    echo started >>'"$TEST_ROOT"'/log; sleep 20 & wait' >/dev/null 2>&1 &
stopped=$!
for _ in $(seq 300); do
    if [ "$(grep -c started "$TEST_ROOT/log" 2>/dev/null)" = 2 ]; then break; fi
    sleep 0.1
done
SECONDS=0
kill -TERM "$stopped"
status=0
wait "$stopped" || status=$?
[ "$status" = 143 ] || fail "a run stopped by SIGTERM gave $status"
[ "$SECONDS" -lt 10 ] || fail "a stopped run went on until its commands ended"
[ "$(sort "$TEST_ROOT/log" | uniq -c | xargs)" = "2 started 2 stopped" ] ||
    fail "the commands were not told to stop: $(cat "$TEST_ROOT/log")"
[ -z "$(ls -A "$TMPDIR")" ] || fail "a stopped run left its copies behind"

echo "All mutants checks passed."
