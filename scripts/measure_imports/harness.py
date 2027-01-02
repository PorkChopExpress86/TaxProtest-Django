"""Measure one county import on real files: seconds by group, and the peak memory of its process.

``harris.py``, ``brazos.py`` and ``brazoria.py`` beside this file each own their county's imports
(ADR-0017): which files to copy, which command to run, and which functions of the county mark the
groups. This file names no county and holds what they share. How to run them, and what the numbers
mean, is in docs/guides/MEASURING_IMPORTS.md, "Measuring an import".

One run, in this process:

1. It refuses any server but the one that ``scripts/dc`` starts, and a disk without enough room.
2. It creates a database, migrates it, and copies the zips into empty folders.
3. It runs the import command in a process of its own, which wraps the marked functions, and reads
   that process's peak resident memory from the kernel when it ends.
4. It prints the groups, then deletes the copies and drops the database.

No code of the import is changed: the marks are set from outside, so this folder can be copied into
an older checkout to measure it. A mark that is missing or never reached fails the run, because the
groups would then be wrong.

    python scripts/measure_imports/harness.py list         # the databases that runs left
    python scripts/measure_imports/harness.py drop NAME

This process imports no Django: the kernel counts what a parent holds as it starts a child in the
child's peak.
"""

from __future__ import annotations

import argparse
import functools
import importlib
import inspect
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
SOURCES = Path("/sources")
#: On the disk that holds the checkout, as the counties' ``var`` folders are, and ignored by Git.
WORK_ROOT = ROOT / ".scratch"
#: The password that ``scripts/dc`` fixes for its own servers. No other server has it.
DC_PASSWORD = "dc-only"
#: Marks the databases that this tool created, the only ones that it drops.
DATABASE_COMMENT = "scripts/measure_imports"
GIB = 1024**3

#: What a marked function does, by the group that its time counts in.
UNPACK, MAP, LOAD = "unpack", "map", "load"

Interval = tuple[float, float]


class Refused(Exception):
    """The run cannot start, or its numbers cannot be used."""


# ---------------------------------------------------------------------- what a county declares


@dataclass(frozen=True)
class Mark:
    """A function of the import whose time is recorded as ``stage``.

    ``targets`` are ``module:name`` or ``module:Class.name``, where the import looks the function
    up. Several serve versions of the code that differ: at least one must exist.
    """

    stage: str
    targets: tuple[str, ...]
    group: str | None = None
    #: Tells runs of one stage apart, such as by year, from the call's arguments.
    label: Callable[..., object] | None = None


@dataclass(frozen=True)
class SourceFile:
    """A file of the sources folder, and its place below the import's download folder."""

    name: str
    place: str
    required: bool = True


@dataclass(frozen=True)
class CountyImport:
    """One import of a county that can be measured."""

    county: str
    help: str
    add_arguments: Callable[[argparse.ArgumentParser], object]
    files: Callable[[argparse.Namespace], list[SourceFile]]
    #: The management command and its arguments.
    command: Callable[[argparse.Namespace], list[str]]
    #: The settings that point the county at the copies, from their folder.
    environment: Callable[[argparse.Namespace, Path], dict[str, str]]
    marks: tuple[Mark, ...]
    #: Whether the load goes on after its marked functions, up to the last write to a table of the
    #: county or the last index built. Otherwise the marked functions are the whole of it.
    load_ends_with_last_write: bool
    #: The most database space it takes, as a multiple of its unpacked files.
    database_ratio: float
    #: Options that only some versions of the command have, added where they exist.
    options_if_known: tuple[str, ...] = ()


# ------------------------------------------------------------------------------------- groups


def _union(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _outside(intervals: Iterable[Interval], others: Iterable[Interval]) -> list[Interval]:
    """The parts of ``intervals`` that no interval of ``others`` covers."""
    left = _union(intervals)
    for start, end in _union(others):
        left = [
            part
            for old_start, old_end in left
            for part in ((old_start, min(old_end, start)), (max(old_start, end), old_end))
            if part[0] < part[1]
        ]
    return left


def _seconds(intervals: Iterable[Interval]) -> float:
    return sum(end - start for start, end in _union(intervals))


@dataclass
class Recording:
    """What the import's process saw, in seconds since the import began."""

    whole: float = 0.0
    #: Stage, label, group, start and end of each marked call.
    calls: list[tuple[str, str, str | None, float, float]] = field(default_factory=list)
    #: The calls of the database, and those of them that wrote a county table or built an index.
    statements: list[Interval] = field(default_factory=list)
    writes: list[Interval] = field(default_factory=list)
    #: While the candidate's tables were staged. ``None`` for an import without a candidate.
    staged: Interval | None = None

    def of(self, group: str) -> list[Interval]:
        return [(start, end) for _, _, kind, start, end in self.calls if kind == group]


@dataclass(frozen=True)
class Groups:
    """The seconds of an import. ``unpacking``, ``checking``, ``loading``, ``rest`` and the part of
    ``maps`` outside the load add up to ``whole``."""

    checking: float
    loading: float
    loading_in_database: float
    maps: float
    maps_in_load: float
    whole: float
    unpacking: float
    rest: float


def grouped(recording: Recording, *, load_ends_with_last_write: bool) -> Groups:
    """Sort an import's time into the groups of issue #707, section 1."""
    loads = _union(recording.of(LOAD))
    if not loads:
        raise Refused("No part of the import was marked as its load.")
    if load_ends_with_last_write:
        start = loads[0][0]
        until = recording.staged[1] if recording.staged else recording.whole
        ends = [end for _, end in recording.writes if start < end <= until]
        if not ends:
            raise Refused("The import wrote no row of a county table after its load began.")
        loads = [(start, max(ends))]
    maps = recording.of(MAP)
    unpacking = _outside(recording.of(UNPACK), loads)
    before_the_end = (recording.staged[0] if recording.staged else 0.0, loads[-1][1])
    checking = _outside([before_the_end], [*loads, *unpacking, *maps])
    maps_outside = _outside(maps, loads)
    loading = _seconds(loads)
    in_load = [
        (max(start, load_start), min(end, load_end))
        for start, end in _union(recording.statements)
        for load_start, load_end in loads
        if start < load_end and end > load_start
    ]
    counted = _seconds(checking) + loading + _seconds(unpacking) + _seconds(maps_outside)
    return Groups(
        checking=_seconds(checking),
        loading=loading,
        loading_in_database=_seconds(in_load),
        maps=_seconds(maps),
        maps_in_load=_seconds(maps) - _seconds(maps_outside),
        whole=recording.whole,
        unpacking=_seconds(unpacking),
        rest=recording.whole - counted,
    )


# --------------------------------------------------------------------- inside the import's process


class Recorder:
    """Records an import's marked functions and database calls while ``recording`` is open."""

    def __init__(self, marks: Sequence[Mark], tables: Iterable[str]):
        self.result = Recording()
        self._marks = marks
        self._tables = re.compile(r"\b(?:" + "|".join(map(re.escape, tables)) + r")\b")
        self._began = time.perf_counter()
        self._put_back: list[tuple[Any, str, Any]] = []

    def _now(self) -> float:
        return time.perf_counter() - self._began

    @contextmanager
    def recording(self) -> Iterator[Recording]:
        from django.db import connection
        from django.db.backends.utils import CursorWrapper

        from counties.common import candidate_lifecycle

        try:
            for mark in self._marks:
                self._set(mark)
            self._replace(
                candidate_lifecycle,
                "staged_candidate_schema",
                self._staging(candidate_lifecycle.staged_candidate_schema),
            )
            # A cursor passes this on to the driver, past ``execute_wrapper``.
            self._replace(CursorWrapper, "copy_expert", self._copying())
            with connection.execute_wrapper(self._executing):
                self._began = time.perf_counter()
                yield self.result
                self.result.whole = self._now()
        finally:
            for owner, name, original in reversed(self._put_back):
                if original is None:
                    delattr(owner, name)
                else:
                    setattr(owner, name, original)

    def check(self) -> None:
        """Refuse the numbers when a marked function never ran."""
        ran = {call[0] for call in self.result.calls}
        unused = [mark.stage for mark in self._marks if mark.stage not in ran]
        if unused:
            raise Refused(
                f"The import never reached: {', '.join(unused)}. Its code changed, or it ended "
                "early, so the groups would be wrong. Correct the marks of the county."
            )

    def _replace(self, owner: Any, name: str, value: Any) -> None:
        self._put_back.append((owner, name, inspect.getattr_static(owner, name, None)))
        setattr(owner, name, value)

    def _set(self, mark: Mark) -> None:
        found = False
        for target in mark.targets:
            module_name, _, path = target.partition(":")
            try:
                owner = importlib.import_module(module_name)
            except ModuleNotFoundError:
                continue
            *parents, name = path.split(".")
            for parent in parents:
                owner = getattr(owner, parent, None)
            original = inspect.getattr_static(owner, name, None)
            if original is None:
                continue
            found = True
            if isinstance(original, staticmethod):
                self._replace(owner, name, staticmethod(self._timed(mark, original.__func__)))
            else:
                self._replace(owner, name, self._timed(mark, original))
        if not found:
            raise Refused(
                f'Nothing to mark for "{mark.stage}": this version of the code has none of '
                f"{', '.join(mark.targets)}. Correct the marks of the county."
            )

    def _timed(self, mark: Mark, function: Callable) -> Callable:
        @functools.wraps(function)
        def timed(*args, **kwargs):
            label = str(mark.label(*args, **kwargs)) if mark.label else ""
            start = self._now()
            try:
                return function(*args, **kwargs)
            finally:
                self.result.calls.append((mark.stage, label, mark.group, start, self._now()))

        return timed

    def _staging(self, staged_candidate_schema: Callable) -> Callable:
        @contextmanager
        def staging(*args, **kwargs):
            with staged_candidate_schema(*args, **kwargs):
                start = self._now()
                try:
                    yield
                finally:
                    self.result.staged = (start, self._now())

        return staging

    def _statement(self, sql: object, start: float) -> None:
        span = (start, self._now())
        self.result.statements.append(span)
        if self._is_write(str(sql)):
            self.result.writes.append(span)

    def _is_write(self, sql: str) -> bool:
        words = sql.lstrip()[:20].upper()
        if words.startswith("WITH"):
            sql = sql[max(sql.upper().find("INSERT INTO"), 0) :]
        elif not words.startswith(("INSERT", "UPDATE", "DELETE", "COPY", "CREATE INDEX")):
            return False
        # The table comes first. The values can be megabytes.
        return self._tables.search(sql[:1000]) is not None

    def _executing(self, execute, sql, params, many, context):
        start = self._now()
        try:
            return execute(sql, params, many, context)
        finally:
            self._statement(sql, start)

    def _copying(self) -> Callable:
        def copy_expert(cursor, sql, *args, **kwargs):
            start = self._now()
            try:
                return cursor.cursor.copy_expert(sql, *args, **kwargs)
            finally:
                self._statement(sql, start)

        return copy_expert


def run_and_record(chosen: CountyImport, options: argparse.Namespace) -> dict[str, Any]:
    """Run the import in this process, and return what the measuring process needs of it."""
    from django.core.management import call_command, get_commands, load_command_class

    from counties.common.county_registry import registration_for
    from counties.common.models import ImportOperation
    from counties.common.tax_models import AssessmentHistory, PropertyJurisdictionExemption

    name, *arguments = chosen.command(options)
    parser = load_command_class(get_commands()[name], name).create_parser("manage.py", name)
    known = {option for action in parser._actions for option in action.option_strings}
    arguments += [option for option in chosen.options_if_known if option in known]
    models = (
        *registration_for(chosen.county).port.tables.models,
        AssessmentHistory,
        PropertyJurisdictionExemption,
    )
    recorder = Recorder(chosen.marks, sorted({model._meta.db_table for model in models}))
    print(f"Running: manage.py {name} {' '.join(arguments)}", flush=True)
    with recorder.recording() as recording:
        call_command(name, *arguments)
    operation = ImportOperation.objects.filter(county=chosen.county).latest("started_at")
    ended = {
        "id": str(operation.pk),
        "status": str(operation.status),
        "warnings": operation.warnings,
        "rows": operation.evidence.get("rows_by_year")
        or operation.evidence.get("rows_by_tax_year"),
        "unavailable": operation.evidence.get("unavailable_years"),
    }
    recorder.check()
    groups = grouped(recording, load_ends_with_last_write=chosen.load_ends_with_last_write)
    return {"groups": vars(groups), "calls": recording.calls, "operation": ended}


# ------------------------------------------------------------------------------ the database


def _server() -> Any:
    """Connect to the server that ``scripts/dc`` started, and refuse any other."""
    import psycopg2

    address = os.environ.get("DATABASE_URL", "")
    if urlparse(address).password != DC_PASSWORD:
        raise Refused(
            "This runs only against the development Postgres. Start it with scripts/dc, and never "
            "in a container of the main stack."
        )
    connection = psycopg2.connect(address)
    connection.autocommit = True
    return connection


def _query(server: Any, sql: str, *parameters: object) -> list[tuple]:
    with server.cursor() as cursor:
        cursor.execute(sql, parameters)
        return cursor.fetchall() if cursor.description else []


def _databases(server: Any) -> dict[str, int]:
    """The databases that this tool created, with the bytes that each takes."""
    rows = _query(
        server,
        "SELECT datname, pg_database_size(oid) FROM pg_database "
        "WHERE shobj_description(oid, 'pg_database') = %s ORDER BY datname",
        DATABASE_COMMENT,
    )
    # One without a size is being dropped by another run.
    return {name: size for name, size in rows if size is not None}


def _create_database(server: Any, name: str, *, start_from: str | None) -> None:
    template = f' TEMPLATE "{start_from}"' if start_from else ""
    _query(server, f'CREATE DATABASE "{name}"{template}')
    _query(server, f"COMMENT ON DATABASE \"{name}\" IS '{DATABASE_COMMENT}'")


def _drop_database(server: Any, name: str) -> None:
    _query(server, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _database_name(text: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", text):
        raise argparse.ArgumentTypeError(
            "use a small letter, then small letters, digits and underscores, 63 at most"
        )
    return text


# ------------------------------------------------------------------------------ files and space


def _selected(files: Sequence[SourceFile], sources: Path) -> list[SourceFile]:
    missing = [file.name for file in files if file.required and not (sources / file.name).is_file()]
    if missing:
        raise Refused(
            f"Not in {sources}: {', '.join(missing)}. Set TAXPROTEST_IMPORT_SOURCES to the folder "
            "that holds them; scripts/dc mounts it there."
        )
    return [file for file in files if (sources / file.name).is_file()]


def _unpacked_bytes(archives: Iterable[Path]) -> int:
    total = 0
    for archive in archives:
        if archive.suffix.lower() == ".zip":
            with zipfile.ZipFile(archive) as contents:
                total += sum(member.file_size for member in contents.infolist())
    return total


def _same_disk(one: Path, other: Path) -> bool:
    """Whether two folders share their free space.

    A container's own disk and a mounted folder have different device numbers, also when both are on
    one disk of the host. So the same size and nearly the same free space count as one disk too.
    """
    if one.stat().st_dev == other.stat().st_dev:
        return True
    usages = shutil.disk_usage(one), shutil.disk_usage(other)
    # Other programs write between the two readings.
    return usages[0].total == usages[1].total and abs(usages[0].free - usages[1].free) < GIB


def _refuse_a_full_disk(needs: Sequence[tuple[Path, int, str]]) -> None:
    """Stop unless each disk has room for all that goes on it.

    ``needs`` are a folder on the disk, the bytes, and what they are for.
    """
    disks: list[list[tuple[Path, int, str]]] = []
    for need in needs:
        for disk in disks:
            if _same_disk(disk[0][0], need[0]):
                disk.append(need)
                break
        else:
            disks.append([need])
    for disk in disks:
        needed = sum(size for _, size, _ in disk)
        free = shutil.disk_usage(disk[0][0]).free
        what = ", ".join(f"{size / GIB:.1f} GiB for {name}" for _, size, name in disk)
        if free < needed:
            raise Refused(
                f"Not enough disk space at {disk[0][0]}: {needed / GIB:.1f} GiB needed ({what}), "
                f"{free / GIB:.1f} GiB free."
            )
        print(
            f"Disk space at {disk[0][0]}: {needed / GIB:.1f} GiB needed at most ({what}), "
            f"{free / GIB:.1f} GiB free"
        )


def _filesystem(folder: Path) -> str:
    """The kind of disk that holds ``folder``, such as ``virtiofs`` for one shared from Windows."""
    mounts = [line.split()[1:3] for line in Path("/proc/mounts").read_text().splitlines()]
    holding = [
        (len(place), index, kind)
        for index, (place, kind) in enumerate(mounts)
        if folder.is_relative_to(place)
    ]
    return max(holding)[2]


# --------------------------------------------------------------------------- the measuring process


def _run_import(arguments: Sequence[str], environment: Mapping[str, str]) -> tuple[int, int]:
    """Run this command again as the import's own process: its exit status and peak memory.

    The kernel gives the peak, in bytes, as the process is reaped. It counts what the process and
    the libraries in it held, or a program that it ran, such as 7z, when that held more.
    """
    process = subprocess.Popen([sys.executable, *arguments], env=environment, cwd=ROOT)
    try:
        _, status, usage = os.wait4(process.pid, 0)
    except BaseException:
        process.kill()
        process.wait()
        raise
    process.returncode = os.waitstatus_to_exitcode(status)
    return process.returncode, usage.ru_maxrss * 1024


def _report(result: Mapping[str, Any], peak: int) -> None:
    stages: dict[tuple[str, str], list[float]] = {}
    for stage, label, _, start, end in sorted(result["calls"], key=lambda call: call[3]):
        stages.setdefault((stage, label), []).append(end - start)
    print("\nStages, in seconds. One can be a part of another.")
    for (stage, label), times in stages.items():
        runs = f"  ({len(times)} times)" if len(times) > 1 else ""
        print(f"  {f'{stage} {label}'.strip():<52}{sum(times):>10.1f}{runs}")
    groups = result["groups"]
    print("\nGroups, in seconds")
    for text, key in (
        ("Reading and checking the files", "checking"),
        ("First staged write to last index built", "loading"),
        ("  of it, waiting for the database", "loading_in_database"),
        ("Reading the map files", "maps"),
        ("  of it, in the group above", "maps_in_load"),
        ("Whole import", "whole"),
        ("  of it, copying, unpacking and removing files", "unpacking"),
        ("  of it, everything else, such as publishing", "rest"),
    ):
        print(f"  {text:<52}{groups[key]:>10.1f}")
    print(f"  {'Peak resident memory, MiB':<52}{peak / 1024**2:>10.0f}")
    operation = result["operation"]
    print(f"\nOperation {operation['id']}: {operation['status']}")
    for what in ("rows", "unavailable"):
        if operation[what]:
            print(f"  {what} by year: {operation[what]}")
    for warning in operation["warnings"]:
        print(f"  warning: {warning[:300]}")


def _measure(chosen: CountyImport, options: argparse.Namespace, arguments: list[str]) -> int:
    from psycopg2 import errors

    server = _server()
    fsync = _query(server, "SHOW fsync")[0][0]
    if fsync != "on" and not options.allow_fsync_off:
        raise Refused(
            "This Postgres does not wait for the disk, so its times mean nothing. Set "
            "TAXPROTEST_DC_FSYNC=on, or pass --allow-fsync-off to try the command out."
        )
    files = _selected(chosen.files(options), options.sources)
    # Random too: each container has the same process numbers, and two can start in one second.
    unique = f"{int(time.time())}_{secrets.token_hex(4)}"
    name = options.keep_database or f"measure_{chosen.county}_{unique}"
    if _query(server, "SELECT 1 FROM pg_database WHERE datname = %s", name):
        raise Refused(f"The database {name} exists. Drop it first, or choose another name.")
    kept = _databases(server)
    if options.start_from and options.start_from not in kept:
        raise Refused(f"No database {options.start_from} that --keep-database kept.")

    options.work_dir.mkdir(parents=True, exist_ok=True)
    zipped = sum((options.sources / file.name).stat().st_size for file in files)
    unpacked = _unpacked_bytes(options.sources / file.name for file in files)
    _refuse_a_full_disk(
        [
            # The import copies the copy before it unpacks it.
            (options.work_dir, 2 * zipped + unpacked, "the zips, twice, and their unpacked files"),
            # Its volume and this container's own disk are on Docker's one virtual disk.
            (
                Path("/"),
                int(unpacked * chosen.database_ratio) + kept.get(options.start_from, 0),
                "the database",
            ),
        ]
    )

    work = Path(tempfile.mkdtemp(prefix="measure-", dir=options.work_dir))
    keep = False
    created_by_another_run = False
    try:
        address = urlparse(os.environ["DATABASE_URL"])._replace(path=f"/{name}").geturl()
        environment = {
            **os.environ,
            **chosen.environment(options, work),
            "DATABASE_URL": address,
            # As in production. With it on, Django also keeps the text of every statement.
            "DEBUG": "0",
        }
        try:
            _create_database(server, name, start_from=options.start_from)
        except (errors.DuplicateDatabase, errors.UniqueViolation):
            created_by_another_run = True
            raise Refused(f"Another run has just created the database {name}.") from None
        subprocess.run(
            [sys.executable, "manage.py", "migrate", "--verbosity", "0"],
            env=environment,
            cwd=ROOT,
            check=True,
        )
        for file in files:
            place = work / "downloads" / file.place
            place.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(options.sources / file.name, place)
        (work / "extracted").mkdir()
        _query(server, "CHECKPOINT")
        print(f"Database {name}, fsync {fsync}")
        print(f"Files copied to {work} ({_filesystem(work)})")
        print(f"Load average before the import: {os.getloadavg()[0]:.2f} on {os.cpu_count()} CPUs")
        sys.stdout.flush()

        keep = options.keep_database is not None
        result_file = work / "result.json"
        status, peak = _run_import([*arguments, "--record-to", str(result_file)], environment)
        if not result_file.exists():
            print(f"\nNo numbers: the import's process ended with exit status {status}.")
            return 1
        _report(json.loads(result_file.read_text()), peak)
        print(f"  database size: {_databases(server)[name] / GIB:.2f} GiB")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if keep:
            # Each value of the variable has a server of its own.
            variable = "TAXPROTEST_DC_FSYNC=on " if fsync == "on" else ""
            print(
                f"Kept the database {name}. Drop it with: {variable}scripts/dc python "
                f"scripts/measure_imports/harness.py drop {name}"
            )
        elif not created_by_another_run:
            _drop_database(server, name)
        server.close()


def _parser(imports: Mapping[str, CountyImport]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure an import of this county. See docs/guides/MEASURING_IMPORTS.md."
    )
    commands = parser.add_subparsers(dest="chosen", required=True)
    for name, each in imports.items():
        command = commands.add_parser(name, help=each.help, description=each.help)
        each.add_arguments(command)
        command.add_argument("--sources", type=Path, default=SOURCES, help=argparse.SUPPRESS)
        command.add_argument(
            "--work-dir",
            type=Path,
            default=WORK_ROOT,
            help="Where to put the copied and unpacked files. The default, .scratch in the "
            "checkout, is on the same disk as the counties' var folders, which an import uses.",
        )
        command.add_argument(
            "--keep-database",
            type=_database_name,
            metavar="NAME",
            help="Give the database this name and keep it, also when the import fails.",
        )
        command.add_argument(
            "--start-from",
            metavar="NAME",
            help="Start from a copy of a database that --keep-database kept, and not an empty one.",
        )
        command.add_argument(
            "--allow-fsync-off",
            action="store_true",
            help="Run although the server does not wait for the disk. The times are then of no "
            "use, but the kept database is.",
        )
        command.add_argument("--record-to", type=Path, help=argparse.SUPPRESS)
    return parser


def _stop(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main(imports: Mapping[str, CountyImport]) -> int:
    arguments = sys.argv[1:]
    options = _parser(imports).parse_args(arguments)
    chosen = imports[options.chosen]
    if options.record_to:
        sys.path.insert(0, str(ROOT))
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "taxprotest.settings")
        import django

        django.setup()
    try:
        if options.record_to:
            options.record_to.write_text(json.dumps(run_and_record(chosen, options)))
            return 0
        # So that a stopped run still deletes its files and database.
        signal.signal(signal.SIGTERM, _stop)
        return _measure(chosen, options, [sys.argv[0], *arguments])
    except Refused as refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
        return 1


def _manage_databases() -> int:
    parser = argparse.ArgumentParser(description="List or drop the databases that runs left.")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    commands.add_parser("drop").add_argument("name")
    options = parser.parse_args()
    try:
        server = _server()
        databases = _databases(server)
        if options.action == "list":
            for name, size in databases.items():
                print(f"{name}  {size / GIB:.2f} GiB")
        elif options.name in databases:
            _drop_database(server, options.name)
        else:
            raise Refused(f"No database {options.name} that this tool created.")
    except Refused as refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_manage_databases())
