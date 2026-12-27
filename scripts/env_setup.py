#!/usr/bin/env python3
"""Create .env and generate or rotate its secrets.

    python3 scripts/env_setup.py                       # create .env, fill missing secrets
    python3 scripts/env_setup.py --rotate              # rotate every generated secret
    python3 scripts/env_setup.py --rotate POSTGRES_PASSWORD
    # Production stack: always name both files
    python3 scripts/env_setup.py -f docker-compose.yml -f docker-compose.prod.yml --rotate

Safe to run at any time. Setup leaves real values alone and only fills keys that are
missing, blank or still a ``change-me`` placeholder. Every other line of .env is kept as it
is, and the file is written with mode 0600. Secret values are never printed.

Postgres reads POSTGRES_PASSWORD only when it first creates its data volume, so a new password
is set on the database role (ALTER ROLE) before .env is written, and .env is left unchanged if
that fails. It is also left as it is when the database volume exists but the database does not
run, and when Docker or Compose cannot tell. Running app services, including those that keep
restarting, are then recreated so they pick up the new values. This runs on the host with only
the standard library: it has to work before docker compose can start, because compose refuses to
start without POSTGRES_PASSWORD.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol, TextIO

ROOT = Path(__file__).resolve().parents[1]

# token_urlsafe output needs no quoting in a DATABASE_URL and holds no "$" for compose to
# interpolate, unlike Django's get_random_secret_key().
GENERATED_KEYS = ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD")
_INFRASTRUCTURE_SERVICES = frozenset({"postgres", "redis"})
# A line that sets a key, in each form that Compose reads: also `export KEY=v` and `KEY: v`.
_LINE = re.compile(
    r"^(?P<export>export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(?P<value>.*)$"
)
_QUOTED = re.compile(r"""(?P<quote>["'])(?P<value>.*?)(?P=quote)""")


class ComposeError(RuntimeError):
    """A docker compose step failed."""


def generate_secret() -> str:
    return secrets.token_urlsafe(50)


def _value(written: str) -> str:
    """The value that Compose reads from what follows the separator, without quotes and comment.

    Escapes, "$" and values over several lines are not handled, by decision
    (.out-of-scope/env-values-read-otherwise-than-compose.md). A quote that is not closed on its
    line stays in the value, so setup leaves that line alone.
    """
    quoted = _QUOTED.match(written)
    if quoted:
        return quoted["value"]
    # Only a space before the "#" starts a comment.
    return written.partition(" #")[0].rstrip()


def _lines(text: str) -> list[str]:
    """The lines with their ends. Unlike str.splitlines(), which also splits at a form feed or
    U+2028, only a line feed ends a line, as in Compose.
    """
    return list(io.StringIO(text))


def parse_values(text: str) -> dict[str, str]:
    values = {}
    for line in _lines(text):
        match = _LINE.match(line.strip())
        if match:
            values[match["key"]] = _value(match["value"])
    return values


def _is_placeholder(value: str | None) -> bool:
    return value is None or value == "" or value.startswith("change-me")


def apply_values(text: str, updates: dict[str, str]) -> str:
    """Replace each updated key on every line that sets it, because Compose takes the last one, and
    append the ones .env does not have yet.
    """
    missing = dict(updates)
    lines = []
    for line in _lines(text):
        match = _LINE.match(line.strip())
        if match and match["key"] in updates:
            ending = "\n" if line.endswith("\n") else ""
            # Whoever sources the file relies on the export.
            line = f"{match['export'] or ''}{match['key']}={updates[match['key']]}{ending}"
            missing.pop(match["key"], None)
        lines.append(line)
    if missing:
        if lines and not lines[-1].endswith("\n"):
            lines.append("\n")
        lines.extend(f"{key}={value}\n" for key, value in missing.items())
    return "".join(lines)


class ComposeStack(Protocol):
    def postgres_running(self) -> bool: ...

    def postgres_volume_exists(self) -> bool: ...

    def postgres_volume(self) -> str: ...

    def set_role_password(self, user: str, database: str, password: str) -> None: ...

    def running_app_services(self) -> tuple[str, ...]: ...

    def recreate(self, services: tuple[str, ...]) -> None: ...


def _without_secrets(message: str) -> str:
    """Drop what Compose quotes from the env file: a value it cannot read, and, in a warning, the
    part of a value after a "$".
    """
    lines = [line for line in message.splitlines() if "level=warning" not in line]
    quoted = r"""(failed to read .*?(?:required variable |(?=["']))).*"""
    return re.sub(quoted, r"\1(hidden)", "\n".join(lines), flags=re.DOTALL)


class DockerCompose:
    """The project's docker compose stack, driven through the docker CLI."""

    def __init__(self, compose_files: Sequence[str], env_file: Path) -> None:
        self._base = ["compose", "--env-file", str(env_file)]
        for compose_file in compose_files:
            self._base += ["-f", compose_file]

    def _run(self, *args: str, stdin: str | None = None) -> str:
        return self._docker(*self._base, *args, stdin=stdin)

    def _docker(self, *args: str, stdin: str | None = None) -> str:
        try:
            result = subprocess.run(
                ["docker", *args],
                input=stdin,
                capture_output=True,
                text=True,
                cwd=ROOT,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ComposeError("docker is not installed") from exc
        if result.returncode != 0:
            raise ComposeError(
                _without_secrets(result.stderr).strip()
                or f"docker {args[0]} failed with exit code {result.returncode}"
            )
        return result.stdout

    def postgres_running(self) -> bool:
        return bool(self._run("ps", "--status", "running", "-q", "postgres").strip())

    def postgres_volume(self) -> str:
        # The services read .env itself, which a new install does not have yet.
        config = self._run("config", "--no-env-resolution", "--format", "json")
        try:
            return str(json.loads(config)["volumes"]["pgdata"]["name"])
        except (KeyError, ValueError) as exc:
            raise ComposeError("Compose's configuration names no pgdata volume") from exc

    def postgres_volume_exists(self) -> bool:
        # By name: a volume made with `docker volume create` has no Compose labels.
        return self.postgres_volume() in self._docker("volume", "ls", "-q").splitlines()

    def set_role_password(self, user: str, database: str, password: str) -> None:
        # The SQL goes in on stdin so the password never appears in a process list.
        role = user.replace('"', '""')
        self._run(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-U",
            user,
            "-d",
            database,
            stdin=f"ALTER ROLE \"{role}\" PASSWORD '{password}';\n",
        )

    def running_app_services(self) -> tuple[str, ...]:
        # One that keeps restarting, for example because its password is wrong, needs the new values
        # too. One that somebody stopped stays stopped.
        listed = self._run("ps", "--status", "running", "--status", "restarting", "--services")
        return tuple(
            service for service in listed.split() if service not in _INFRASTRUCTURE_SERVICES
        )

    def recreate(self, services: tuple[str, ...]) -> None:
        self._run("up", "-d", "--no-deps", *services)


def _first_wrong_line(error: UnicodeDecodeError) -> int:
    """The line, counted from 1, of the byte that is not UTF-8."""
    return len(error.object[: error.start + 1].splitlines())


def _write_private(path: Path, text: str) -> Path:
    """Write text beside path with mode 0600 and return the temporary file."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(name, 0o600)
    return Path(name)


def main(
    argv: Sequence[str] | None = None,
    *,
    compose: ComposeStack | None = None,
    out: TextIO = sys.stdout,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--rotate",
        nargs="*",
        choices=GENERATED_KEYS,
        metavar="KEY",
        help=f"Generate new values (default: all of {', '.join(GENERATED_KEYS)})",
    )
    parser.add_argument(
        "-f",
        "--compose-file",
        action="append",
        default=[],
        help="Compose file of the stack to update (repeatable; default: docker-compose.yml)",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Print the command that recreates the app services instead of running it",
    )
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env", help=argparse.SUPPRESS)
    parser.add_argument(
        "--example", type=Path, default=ROOT / ".env.example", help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)
    env_path: Path = args.env_file
    compose_files = "".join(f" -f {name}" for name in args.compose_file)
    compose_command = f"docker compose{compose_files}"

    created = not env_path.exists()
    unwritten = f"{env_path.name} {'was not created' if created else 'is unchanged'}."
    source: Path = args.example if created else env_path
    try:
        # Drops a byte order mark, which would hide the first key.
        text = source.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        # Without the line's text, which can be a secret.
        advice = (
            f"{source.name} is not valid UTF-8, first on line {_first_wrong_line(exc)}. "
            "Save the file as UTF-8 and run this again. "
        )
        if not created:
            advice += (
                "If the wrong character is in the value of POSTGRES_PASSWORD and the database "
                "already exists, saving the file changes the password that Compose reads, but not "
                "the one in the database. Then also run "
                f"`python3 scripts/env_setup.py{compose_files} --rotate POSTGRES_PASSWORD` while "
                "the database runs. "
            )
        print(f"{advice}{unwritten}", file=out)
        return 1
    values = parse_values(text)
    rotating = set(GENERATED_KEYS if args.rotate == [] else args.rotate or ())
    updates = {
        key: generate_secret()
        for key in GENERATED_KEYS
        if key in rotating or _is_placeholder(values.get(key))
    }

    if not updates:
        if not created:
            os.chmod(env_path, 0o600)
        print(f"{env_path.name} is set up; nothing to generate.", file=out)
        return 0

    temporary = _write_private(env_path, apply_values(text, updates))
    # Compose needs a password to answer, and .env may not have one yet.
    stack = compose or DockerCompose(args.compose_file, temporary)
    try:
        # Asked before anything changes, because it can fail.
        services = stack.running_app_services()
        if "POSTGRES_PASSWORD" in updates:
            if not created and stack.postgres_running():
                stack.set_role_password(
                    values.get("POSTGRES_USER") or "taxprotest",
                    values.get("POSTGRES_DB") or "taxprotest",
                    updates["POSTGRES_PASSWORD"],
                )
            elif stack.postgres_volume_exists():
                start = f"`{compose_command} up -d postgres --wait`"
                if created:
                    advice = (
                        f"The database volume {stack.postgres_volume()} already exists, but "
                        f"{env_path.name} is missing. If the database was used before, its "
                        f"password was in the old {env_path.name}. Put the old {env_path.name} "
                        f"back. If it is lost or there never was one, copy {args.example.name} to "
                        f"{env_path.name}, set everything but the secrets (as it was, if the "
                        f"database was used), start the database with {start} and run this again "
                        "to give it a new password."
                    )
                else:
                    advice = (
                        "The database volume already exists and may hold data, so the password is "
                        "only changed while the database runs. "
                    )
                    if not values.get("POSTGRES_PASSWORD"):
                        advice += (
                            f"First set POSTGRES_PASSWORD=change-me in {env_path.name}, because "
                            "Compose needs a value. "
                        )
                    advice += f"Start it with {start} and run this again."
                print(f"{advice} {unwritten}", file=out)
                return 1
        os.replace(temporary, env_path)
    except ComposeError as exc:
        error = str(exc).replace(str(temporary), str(env_path))
        print(f"Stopped, because Docker gave an error: {error}\n{unwritten}", file=out)
        return 1
    finally:
        temporary.unlink(missing_ok=True)

    verb = "Created" if created else "Updated"
    print(f"{verb} {env_path.name}: generated {', '.join(updates)}.", file=out)
    if "DJANGO_SECRET_KEY" in updates and not created:
        print("A new DJANGO_SECRET_KEY signs everyone out of the site.", file=out)
    if "REDIS_PASSWORD" in values:
        print("REDIS_PASSWORD is not used by any service, so it was left alone.", file=out)

    if services:
        recreate_command = f"{compose_command} up -d --no-deps {' '.join(services)}"
        if args.no_restart:
            print(f"Recreate the running services to use it: {recreate_command}", file=out)
        else:
            try:
                (compose or DockerCompose(args.compose_file, env_path)).recreate(services)
            except ComposeError as exc:
                print(f"Could not recreate {', '.join(services)}: {exc}", file=out)
                print(f"Run: {recreate_command}", file=out)
                return 1
            print(f"Recreated {', '.join(services)}.", file=out)
    print(
        "The Django admin password lives in the database, not .env. Change it with "
        f"`{compose_command} exec web python manage.py changepassword <username>`.",
        file=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
