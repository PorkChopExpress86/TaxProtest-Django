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

A mutant is caught when the command exits 1 and names a failed test, as pytest does. Any other
failure is "unclear", and the end of its output says which it is: a mutant that stops the tests from
starting shows nothing about them, so rewrite it; a shell test that ``set -e`` ended did catch it.
Exits 0 only when every mutant is caught.
"""

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
# pytest's summary lines and the ones scripts/tests print. A captured log line has more spaces.
FAILURE = re.compile(r"FAILED |ERROR \S|SUBFAILED|FAIL: ")

running: set[subprocess.Popen[str]] = set()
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


def read_mutants(source: str, files: list[str]) -> dict[str, dict[str, str]]:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text()
        mutants = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as error:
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
        original = path.read_text()
        found = original.count(mutant["old"])
        if found != 1:
            stop(f"{name}: old occurs {found} times in {mutant['file']}, not once")
        if mutant["old"] == mutant["new"]:
            stop(f"{name}: old and new are the same")
        # Every test that imports it would fail, which looks like a mutant well caught.
        changed = original.replace(mutant["old"], mutant["new"])
        if path.suffix == ".py" and is_python(original) and not is_python(changed):
            stop(f"{name}: leaves {mutant['file']} with a syntax error")
    return mutants


def checkout_files() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if listed.returncode:
        stop(f"cannot list the files of {ROOT}: {listed.stderr.strip()}")
    # A tracked file can be deleted here and not yet committed.
    names = [name for name in listed.stdout.split("\0") if name]
    return [name for name in names if (ROOT / name).is_symlink() or (ROOT / name).is_file()]


def copy_checkout(files: list[str], directory: Path, mutant: dict[str, str] | None) -> Path:
    for name in files:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target, follow_symlinks=False)
    if mutant:
        path = directory / mutant["file"]
        path.write_text(path.read_text().replace(mutant["old"], mutant["new"]))
    return directory


def run(command: list[str], directory: Path) -> tuple[int, str]:
    if stopping.is_set():
        return 143, ""
    process = subprocess.Popen(
        command,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    running.add(process)
    output, _ = process.communicate()
    running.discard(process)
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


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1].startswith("--"):
        stop("usage: scripts/mutants.py <mutants.toml | -> <command...>")
    command, files = sys.argv[2:], checkout_files()
    # Not a sibling whose name only starts the same, such as a directory of worktrees.
    names_root = re.compile(re.escape(str(ROOT)) + r"(?![\w.-])")
    if any(names_root.search(word) for word in command):
        stop(f"the command names {ROOT}, but it runs in a copy: use paths from the root")
    mutants = read_mutants(sys.argv[1], files)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    jobs = int(os.environ.get("MUTANTS_JOBS", "4"))

    with (
        tempfile.TemporaryDirectory(prefix="mutants-") as directory,
        ThreadPoolExecutor(jobs) as pool,
    ):
        copies = Path(directory)
        try:
            # All made before the first run starts, so an edit during the run is in none of them.
            unchanged_copy = copy_checkout(files, copies / "unchanged", None)
            mutant_copies = {
                name: copy_checkout(files, copies / f"mutant-{number}", mutant)
                for number, (name, mutant) in enumerate(mutants.items())
            }
            unchanged = pool.submit(run, command, unchanged_copy)
            runs = {name: pool.submit(run, command, copy) for name, copy in mutant_copies.items()}
            code, output = unchanged.result()
            if code:
                stop(f"the command exits {code} without any mutant:{last_lines(output)}")
            caught = sum(report(name, *finished.result()) for name, finished in runs.items())
        except BaseException:
            # SIGTERM, not SIGKILL: scripts/dc needs the chance to remove its container.
            stopping.set()
            pool.shutdown(wait=False, cancel_futures=True)
            for process in running.copy():
                process.terminate()
            raise
    print(f"{caught} of {len(mutants)} mutants caught")
    return 0 if caught == len(mutants) else 1


if __name__ == "__main__":
    sys.exit(main())
