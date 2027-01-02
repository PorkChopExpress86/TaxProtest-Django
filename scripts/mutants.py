#!/usr/bin/env python3
"""Break the code one way at a time and report which breakages the tests catch.

    scripts/mutants.py <mutants.toml | -> <command...>

Each table in the TOML file is one mutant: a file, by its path from the checkout's root, and the
text to replace in it, which must occur there exactly once. ``-`` reads the TOML from stdin:

    scripts/mutants.py - scripts/dc pytest -q counties/harris/tests/test_source_check.py <<'EOF'
    [no-timeout]
    file = "counties/harris/source_check.py"
    old = "timeout=15,"
    new = ""
    EOF

The command runs in a copy of this checkout per mutant, uncommitted changes included, so the
checkout itself never changes. The command starts in the copy's root: name files by their paths from
there. MUTANTS_JOBS (default 4) copies run at once. One more copy stays unchanged and must pass,
because a test that fails anyway catches nothing.

When a mutant changes the script that the command starts, such as scripts/dc, the command starts
an unchanged copy beside it, so that the tests themselves still run, and a line on stderr says so.
Then only a test that reads or runs the script at its own path can catch the mutant. This needs a
script that begins with ``#!``, and the command must name it before any other file of the checkout
and before any option ``-c`` or ``-m``, be it of ``bash`` or of ``ionice -c 3``. Any other script
runs with the mutant in it, and can hide that a test failed.

A mutant is caught when the command exits 1 and names a failed test, as pytest does. Any other
failure is "unclear", and the end of its output says which it is: a mutant that stops the tests from
starting shows nothing about them, so rewrite it; a shell test that ``set -e`` ended did catch it.
Exits 0 only when every mutant is caught.

On Windows, call it from Git Bash with ``python``: ``python scripts/mutants.py - scripts/dc ...``.
Ctrl+C stops the commands and removes the copies there too. A Python that ``kill -9`` ends, or on
Windows ``kill``, a time limit or Windows itself, cannot do that. The next run removes its copies,
once its commands have ended too. Its containers stay, and one that still runs does not keep the
copies: see "No container left behind" in docs/guides/WORKTREES.md.
"""

import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
if WINDOWS:
    import _winapi
else:
    import fcntl

#: The mark of a directory of copies is the file beside it with this after the directory's name.
MARK = ".mark"

# pytest's summary lines and the ones scripts/tests print. A captured log line has more spaces.
FAILURE = re.compile(r"FAILED |ERROR \S|SUBFAILED|FAIL: ")

#: The running commands, each with the copy it runs in.
running: dict[subprocess.Popen[str], Path] = {}
stopping = threading.Event()


def stop(message: str) -> NoReturn:
    print(f"scripts/mutants.py: {message}", file=sys.stderr)
    sys.exit(2)


def is_python(text: str) -> bool:
    try:
        compile(text, "mutant", "exec")
    except SyntaxError:
        return False
    return True


def mutated(original: str, mutant: dict[str, str]) -> tuple[str, int]:
    """The file's text with the mutant in it, and how often ``old`` occurs.

    A mutant's line breaks stand for the file's, which are CRLF in some files.
    """
    old = "\r?\n".join(re.escape(line) for line in mutant["old"].split("\n"))
    new = mutant["new"].replace("\n", "\r\n" if "\r\n" in original else "\n")
    return re.subn(old, lambda _: new, original)


def read_mutants(source: str, files: list[str]) -> dict[str, dict[str, str]]:
    try:
        content = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
        mutants = tomllib.loads(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        stop(f"cannot read the mutants: {error}")
    if not mutants:
        stop("no mutants given")
    for name, mutant in mutants.items():
        if not isinstance(mutant, dict) or set(mutant) != {"file", "old", "new"}:
            stop(f"{name}: needs file, old and new, and nothing else")
        # An absolute path, one with ".." or a link would lead out of the copy, into a real file.
        path = ROOT / mutant["file"]
        if mutant["file"] not in files or path.is_symlink():
            stop(f"{name}: {mutant['file']} is not the path of a checkout file from its root")
        original = path.read_bytes().decode("utf-8")
        changed, found = mutated(original, mutant)
        if found != 1:
            stop(f"{name}: old occurs {found} times in {mutant['file']}, not once")
        if mutant["old"] == mutant["new"]:
            stop(f"{name}: old and new are the same")
        # Every test that imports it would fail, which looks like a mutant well caught.
        if path.suffix == ".py" and is_python(original) and not is_python(changed):
            stop(f"{name}: leaves {mutant['file']} with a syntax error")
    return mutants


def checkout_files() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
    )
    if listed.returncode:
        stop(f"cannot list the files of {ROOT}: {listed.stderr.strip()}")
    # A tracked file can be deleted here and not yet committed.
    names = [name for name in listed.stdout.split("\0") if name]
    return [name for name in names if (ROOT / name).is_symlink() or (ROOT / name).is_file()]


def hold(mark: Path) -> int:
    """Make the mark, which is held until this run and every command that it started have ended.

    The system lets go of it then, however they end. On Linux the commands inherit the lock. On
    Windows ``through_bash`` opens the file for them too.
    """
    if WINDOWS:
        return os.open(mark, os.O_CREAT | os.O_RDWR)
    # Locked before it has the name by which another run finds it.
    unnamed = mark.with_suffix(".new")
    descriptor = os.open(unnamed, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    unnamed.rename(mark)
    return descriptor


@contextmanager
def held_by_nobody(mark: Path) -> Iterator[None]:
    """Raise an OSError when something holds the mark, and keep others from taking it meanwhile."""
    if not WINDOWS:
        with mark.open() as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        return
    # The first 0 shares the file with nobody. Renaming the directory would show less: once a
    # container has read it, Windows refuses that although nothing runs any more.
    access, existing = _winapi.GENERIC_READ, _winapi.OPEN_EXISTING
    handle = _winapi.CreateFile(str(mark), access, 0, 0, existing, 0, 0)
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


def remove_left_copies() -> None:
    """Remove the copies of earlier runs that were ended before they could do it."""
    for mark in Path(tempfile.gettempdir()).glob(f"mutants-*{MARK}"):
        directory = mark.with_suffix("")
        # An error says that the mark is held, another user's, or gone by now.
        with suppress(OSError):
            with held_by_nobody(mark):
                existed = os.path.lexists(directory)
                # It does not follow a link that is in the directory's place.
                shutil.rmtree(directory, ignore_errors=True)
                remains = os.path.lexists(directory)
            # Only now, so that the next run tries again when this one could not remove it all.
            if not remains:
                mark.unlink()
            if existed:
                result = "could not remove all of" if remains else "removed"
                message = f"{result} {directory}, copies of a run that was ended"
                print(f"scripts/mutants.py: {message}", file=sys.stderr)


@contextmanager
def directory_for_copies() -> Iterator[tuple[Path, int]]:
    """A directory, and the descriptor that holds its mark."""
    remove_left_copies()
    directory = tempfile.TemporaryDirectory(prefix="mutants-")
    mark = Path(directory.name).with_suffix(MARK)
    descriptor = hold(mark)
    try:
        yield Path(directory.name), descriptor
    finally:
        try:
            # Windows keeps a directory that a program works in, and one that a stopped command had
            # started can outlive it for a moment.
            for _ in range(100 if WINDOWS else 0):
                try:
                    directory.cleanup()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                directory.cleanup()
        finally:
            os.close(descriptor)
        # Another run that has found the mark by now removes it.
        with suppress(OSError):
            mark.unlink()


def started_script(command: list[str], files: list[str]) -> int | None:
    """Where the command names the script that it starts, also behind ``timeout 9`` or ``bash``."""
    for place, word in enumerate(command):
        # What follows `bash -c` or `python -m` is the code or the module to run, and then only its
        # arguments. Both options can be joined with others, as in `bash -ce` and `python -Bm`.
        # `find -exec` is followed by a command, and `bash -em` by a script.
        if re.fullmatch(r"-(?!exec)[A-Za-z]*c[A-Za-z]*|-[BEIOSsuv]*m", word):
            return None
        # The first word is looked up on PATH when it has no slash.
        if posixpath.normpath(word) in files and (place or "/" in word):
            # A first file without this line is taken for what the command works on, as in
            # `grep x code.py`. A link can lead to a folder, or nowhere.
            path = ROOT / word
            return place if path.is_file() and path.read_bytes().startswith(b"#!") else None
    return None


def unchanged_name(script: str, files: list[str]) -> str:
    """A name for a copy of the script in its folder, which no file of the checkout has."""
    folder, name = posixpath.split(script)
    while posixpath.normpath(path := posixpath.join(folder, name := f"unchanged-{name}")) in files:
        pass
    return path


def copy_checkout(
    files: list[str],
    directory: Path,
    mutant: dict[str, str] | None,
    beside: dict[str, str],
) -> Path:
    """Copy the files, and the keys of ``beside`` also to its values, and apply the mutant."""
    for name in files:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target, follow_symlinks=False)
    for name, other in beside.items():
        shutil.copy2(ROOT / name, directory / other)
    if mutant:
        path = directory / mutant["file"]
        changed, _ = mutated(path.read_bytes().decode("utf-8"), mutant)
        path.write_bytes(changed.encode("utf-8"))
    return directory


def find_bash() -> str:
    # Not a bare "bash": Windows looks for that in System32 first, where WSL can have its own.
    return shutil.which("bash") or stop("needs Bash: run it from Git Bash")


def through_bash(command: list[str], directory: Path) -> list[str]:
    """Start the command from a Bash script, because Windows itself cannot start one.

    A file, because Git's Bash expands wildcards and braces in the arguments that Python gives it.
    It records the process id that Git Bash knows, which ``tell_to_stop`` needs. ``exec`` keeps it.
    It opens the mark of the copies, and so do all programs that the command starts: see ``hold``.
    """
    script, process_id = directory.with_suffix(".sh"), directory.with_suffix(".pid")
    mark = directory.parent.with_suffix(MARK)
    script.write_text(
        f"exec 8<{shlex.quote(mark.as_posix())}\n"
        f"echo $$ >{shlex.quote(process_id.as_posix())}\n"
        f"exec {shlex.join(command)}\n",
        encoding="utf-8",
        newline="\n",
    )
    return [find_bash(), script.as_posix()]


def tell_to_stop(process: subprocess.Popen[str], directory: Path) -> bool:
    """Send SIGTERM, not SIGKILL: scripts/dc needs the chance to remove its container.

    Returns whether the command got it, or has already ended.
    """
    if not WINDOWS:
        process.terminate()
        return True
    # `terminate` ends a process at once on Windows. A Bash there can send another one a signal.
    process_id = directory.with_suffix(".pid")
    sent = subprocess.run(
        [find_bash(), "-c", 'kill -TERM "$(cat "$0")"', process_id.as_posix()],
        stderr=subprocess.DEVNULL,
    )
    # A Ctrl+C at the terminal reaches the commands too, and can have ended this one.
    return sent.returncode == 0 or process.poll() is not None


def stop_commands() -> None:
    told: set[subprocess.Popen[str]] = set()
    # Again for a command that has only just started and has not recorded its process id yet.
    while waiting := [item for item in running.copy().items() if item[0] not in told]:
        told.update(process for process, directory in waiting if tell_to_stop(process, directory))


def finished(future: "Future[tuple[int, str]]") -> tuple[int, str]:
    # In short waits, because Windows handles a Ctrl+C only between them.
    while not future.done():
        wait([future], timeout=0.5)
    return future.result()


def run(command: list[str], directory: Path, held: int) -> tuple[int, str]:
    if stopping.is_set():
        return 143, ""
    process = subprocess.Popen(
        through_bash(command, directory) if WINDOWS else command,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        pass_fds=() if WINDOWS else (held,),
    )
    running[process] = directory
    output, _ = process.communicate()
    del running[process]
    return process.returncode, output


def report(name: str, code: int, output: str) -> bool:
    """Print one mutant's result and return whether it was caught."""
    failures = [line for line in output.splitlines() if FAILURE.match(line)]
    # A crash while Django or Compose starts exits 1 too, and names no failure.
    caught = code == 1 and bool(failures)
    if caught:
        more = f"\n    and {len(failures) - 10} more" if len(failures) > 10 else ""
        listed = "".join(f"\n    {line[:160]}" for line in failures[:10])
        print(f"caught    {name}{listed}{more}", flush=True)
    elif code == 0:
        print(f"SURVIVED  {name}", flush=True)
    else:
        print(f"UNCLEAR   {name} (exit {code}){last_lines(output)}", flush=True)
    return caught


def last_lines(output: str) -> str:
    return "".join(f"\n    {line[:160]}" for line in output.strip().splitlines()[-8:])


def names_checkout() -> re.Pattern[str]:
    """Finds this checkout's path in a command, on Windows as C:\\..., C:/... and /c/... ."""
    # Not a sibling whose name only starts the same, such as a directory of worktrees.
    end = r"(?![\w.-])"
    if not WINDOWS:
        return re.compile(re.escape(str(ROOT)) + end)
    drive = re.escape(ROOT.drive.rstrip(":"))
    names = r"[\\/]+".join(re.escape(name) for name in ROOT.parts[1:])
    return re.compile(rf"(?:{drive}:|/{drive})[\\/]+{names}{end}", re.IGNORECASE)


def main() -> int:
    if WINDOWS:
        # As on Linux, whatever the console or the file at the other end would use.
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
    if len(sys.argv) < 3 or sys.argv[1].startswith("--"):
        stop("usage: scripts/mutants.py <mutants.toml | -> <command...>")
    command, files = sys.argv[2:], checkout_files()
    names_root = names_checkout()
    if any(names_root.search(word) for word in command):
        stop(f"the command names {ROOT}, but it runs in a copy: use paths from the root")
    mutants = read_mutants(sys.argv[1], files)
    beside = {}
    place = started_script(command, files)
    if place is not None:
        script = posixpath.normpath(command[place])
        if any(mutant["file"] == script for mutant in mutants.values()):
            # As it is written in the command, where a "./" can be needed.
            other = unchanged_name(command[place], files)
            beside = {script: other}
            command = [*command[:place], other, *command[place + 1 :]]
            message = (
                f"a mutant changes {script}, so the command starts an unchanged copy of {script}"
            )
            print(f"scripts/mutants.py: {message}", file=sys.stderr, flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    jobs = int(os.environ.get("MUTANTS_JOBS", "4"))

    with (
        directory_for_copies() as (copies, held),
        ThreadPoolExecutor(jobs) as pool,
    ):
        try:
            # All made before the first run starts, so an edit during the run is in none of them.
            unchanged_copy = copy_checkout(files, copies / "unchanged", None, beside)
            mutant_copies = {
                name: copy_checkout(files, copies / f"mutant-{number}", mutant, beside)
                for number, (name, mutant) in enumerate(mutants.items())
            }
            unchanged = pool.submit(run, command, unchanged_copy, held)
            runs = {
                name: pool.submit(run, command, copy, held) for name, copy in mutant_copies.items()
            }
            code, output = finished(unchanged)
            if code:
                stop(f"the command exits {code} without any mutant:{last_lines(output)}")
            caught = sum(report(name, *finished(future)) for name, future in runs.items())
        except BaseException:
            stopping.set()
            pool.shutdown(wait=False, cancel_futures=True)
            stop_commands()
            raise
    print(f"{caught} of {len(mutants)} mutants caught")
    return 0 if caught == len(mutants) else 1


if __name__ == "__main__":
    sys.exit(main())
