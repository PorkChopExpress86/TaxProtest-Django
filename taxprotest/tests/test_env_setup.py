"""Contract tests for scripts/env_setup.py, the .env setup and secret-rotation command."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.test import SimpleTestCase

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "env_setup.py"
_spec = importlib.util.spec_from_file_location("env_setup", _SCRIPT)
assert _spec is not None and _spec.loader is not None
env_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(env_setup)

EXAMPLE = (
    "# Required\n"
    "DJANGO_SECRET_KEY=change-me\n"
    "POSTGRES_PASSWORD=change-me\n"
    "POSTGRES_USER=taxprotest\n"
    "POSTGRES_DB=taxprotest\n"
    "DEBUG=0\n"
)
OLD_ENV = "DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=old-pw\n"
# Characters that end a line for str.splitlines(), but not for Compose.
NOT_LINE_ENDS = "\v\f\x1c\x1d\x1e\x85\u2028\u2029"
# Forms, besides a plain KEY=value, in which Compose reads a key.
LINE_FORMS = (
    "export {key}={value}",
    "export\t{key}={value}",
    "export   {key}={value}",
    "{key} = {value}",
    "{key} ={value}",
    "{key}: {value}",
    "{key}:{value}",
    "{key} : {value}",
)


class FakeCompose:
    def __init__(
        self,
        *,
        postgres_running: bool = False,
        postgres_volume: bool = False,
        alter_fails: bool = False,
        app_services: tuple[str, ...] = (),
    ) -> None:
        self._running = postgres_running
        self._volume = postgres_volume
        self._alter_fails = alter_fails
        self._app_services = app_services
        self.role_passwords: list[tuple[str, str, str]] = []
        self.recreated: list[tuple[str, ...]] = []

    def postgres_running(self) -> bool:
        return self._running

    def postgres_volume_exists(self) -> bool:
        return self._volume

    def set_role_password(self, user: str, database: str, password: str) -> None:
        if self._alter_fails:
            raise env_setup.ComposeError("ALTER ROLE failed")
        self.role_passwords.append((user, database, password))

    def running_app_services(self) -> tuple[str, ...]:
        return self._app_services

    def recreate(self, services: tuple[str, ...]) -> None:
        self.recreated.append(services)


class EnvSetupTests(SimpleTestCase):
    def _run(self, directory: str, compose: FakeCompose, *args: str) -> tuple[int, str]:
        out = StringIO()
        code = env_setup.main(
            [
                "--env-file",
                str(Path(directory) / ".env"),
                "--example",
                str(Path(directory) / ".env.example"),
                *args,
            ],
            compose=compose,
            out=out,
        )
        return code, out.getvalue()

    def _write(self, directory: str, name: str, text: str) -> Path:
        path = Path(directory) / name
        path.write_text(text)
        return path

    def test_creates_env_from_example_and_fills_placeholders(self) -> None:
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            code, output = self._run(directory, FakeCompose())
            env_path = Path(directory) / ".env"
            values = env_setup.parse_values(env_path.read_text())
            mode = stat.S_IMODE(env_path.stat().st_mode)
            text = env_path.read_text()

        self.assertEqual(code, 0)
        self.assertIn("# Required\n", text)
        self.assertEqual(values["POSTGRES_USER"], "taxprotest")
        for key in ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD"):
            self.assertNotEqual(values[key], "change-me")
            self.assertGreaterEqual(len(values[key]), 40)
            self.assertNotIn(values[key], output)
        self.assertEqual(mode, 0o600)

    def test_setup_keeps_real_values_and_unrelated_lines(self) -> None:
        existing = (
            "DJANGO_SECRET_KEY=kept-secret\n"
            "# local dev\n"
            "DEBUG=1\n"
            "POSTGRES_PASSWORD=kept-password\n"
        )
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(directory, ".env", existing)
            env_path.chmod(0o755)
            code, _ = self._run(directory, FakeCompose(postgres_running=True))
            text = env_path.read_text()
            mode = stat.S_IMODE(env_path.stat().st_mode)

        self.assertEqual(code, 0)
        self.assertEqual(text, existing)
        self.assertEqual(mode, 0o600)

    def test_missing_generated_keys_are_appended(self) -> None:
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(directory, ".env", "DEBUG=1\nPOSTGRES_PASSWORD=kept\n")
            code, _ = self._run(directory, FakeCompose())
            values = env_setup.parse_values(env_path.read_text())

        self.assertEqual(code, 0)
        self.assertEqual(values["POSTGRES_PASSWORD"], "kept")
        self.assertEqual(values["DEBUG"], "1")
        self.assertGreaterEqual(len(values["DJANGO_SECRET_KEY"]), 40)

    def test_generated_values_are_safe_in_a_database_url_and_compose(self) -> None:
        for _ in range(200):
            value = env_setup.generate_secret()
            self.assertRegex(value, r"^[A-Za-z0-9_-]+$")

    def test_rotation_updates_the_database_role_before_writing_and_recreates_services(
        self,
    ) -> None:
        compose = FakeCompose(
            postgres_running=True, postgres_volume=True, app_services=("web", "worker")
        )
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(
                directory,
                ".env",
                "DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=old-pw\nPOSTGRES_USER=tp\n"
                "POSTGRES_DB=tpdb\n",
            )
            code, output = self._run(directory, compose, "--rotate")
            values = env_setup.parse_values(env_path.read_text())

        self.assertEqual(code, 0)
        self.assertNotEqual(values["DJANGO_SECRET_KEY"], "old-key")
        self.assertNotEqual(values["POSTGRES_PASSWORD"], "old-pw")
        self.assertEqual(compose.role_passwords, [("tp", "tpdb", values["POSTGRES_PASSWORD"])])
        self.assertEqual(compose.recreated, [("web", "worker")])
        self.assertNotIn(values["POSTGRES_PASSWORD"], output)
        self.assertNotIn(values["DJANGO_SECRET_KEY"], output)

    def test_rotating_one_key_leaves_the_other_alone(self) -> None:
        compose = FakeCompose(postgres_running=True, postgres_volume=True)
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(
                directory, ".env", "DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=old-pw\n"
            )
            code, _ = self._run(directory, compose, "--rotate", "DJANGO_SECRET_KEY")
            values = env_setup.parse_values(env_path.read_text())

        self.assertEqual(code, 0)
        self.assertEqual(values["POSTGRES_PASSWORD"], "old-pw")
        self.assertNotEqual(values["DJANGO_SECRET_KEY"], "old-key")
        self.assertEqual(compose.role_passwords, [])

    def test_failed_role_update_leaves_env_unchanged(self) -> None:
        original = "DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=old-pw\n"
        compose = FakeCompose(
            postgres_running=True, postgres_volume=True, alter_fails=True, app_services=("web",)
        )
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(directory, ".env", original)
            code, output = self._run(directory, compose, "--rotate")
            text = env_path.read_text()
            leftovers = sorted(p.name for p in Path(directory).iterdir())

        self.assertEqual(code, 1)
        self.assertEqual(text, original)
        self.assertEqual(compose.recreated, [])
        self.assertEqual(leftovers, [".env", ".env.example"])
        self.assertIn("ALTER ROLE failed", output)

    def test_refuses_to_change_the_database_password_while_its_data_is_offline(self) -> None:
        original = "DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=old-pw\n"
        compose = FakeCompose(postgres_running=False, postgres_volume=True)
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            env_path = self._write(directory, ".env", original)
            code, output = self._run(directory, compose, "--rotate")
            text = env_path.read_text()

        self.assertEqual(code, 1)
        self.assertEqual(text, original)
        self.assertIn("docker compose up -d postgres", output)

    def test_no_restart_prints_the_command_instead(self) -> None:
        compose = FakeCompose(postgres_running=True, postgres_volume=True, app_services=("web",))
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            self._write(directory, ".env", "DJANGO_SECRET_KEY=old\nPOSTGRES_PASSWORD=old\n")
            code, output = self._run(
                directory, compose, "--rotate", "DJANGO_SECRET_KEY", "--no-restart"
            )

        self.assertEqual(code, 0)
        self.assertEqual(compose.recreated, [])
        self.assertIn("docker compose up -d --no-deps web", output)

    def test_real_values_stay_in_every_form_that_compose_reads(self) -> None:
        for form in LINE_FORMS:
            with self.subTest(form=form), TemporaryDirectory() as directory:
                original = "".join(
                    form.format(key=key, value="kept") + "\n" for key in env_setup.GENERATED_KEYS
                )
                env_path = self._write(directory, ".env", original)
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, output = self._run(directory, compose)

                self.assertEqual(code, 0)
                self.assertIn("nothing to generate", output)
                self.assertEqual(env_path.read_text(), original)
                self.assertEqual(compose.role_passwords, [])

    def test_rotation_replaces_the_line_in_every_form_that_compose_reads(self) -> None:
        for form in LINE_FORMS:
            with self.subTest(form=form), TemporaryDirectory() as directory:
                line = form.format(key="POSTGRES_PASSWORD", value="old")
                env_path = self._write(
                    directory, ".env", f"DJANGO_SECRET_KEY=kept\n{line}\nDEBUG=1\n"
                )
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, _ = self._run(directory, compose, "--rotate", "POSTGRES_PASSWORD")

                self.assertEqual(code, 0)
                ((_, _, password),) = compose.role_passwords
                # Whoever sources the file relies on the export.
                export = line.partition("POSTGRES_PASSWORD")[0]
                self.assertEqual(
                    env_path.read_text(),
                    f"DJANGO_SECRET_KEY=kept\n{export}POSTGRES_PASSWORD={password}\nDEBUG=1\n",
                )

    def test_a_new_value_goes_on_every_line_of_the_key_whatever_its_form(self) -> None:
        comments = "# POSTGRES_PASSWORD=old\n#export POSTGRES_PASSWORD=old\n"
        with TemporaryDirectory() as directory:
            env_path = self._write(
                directory,
                ".env",
                f"{comments}DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD=real\n"
                "export POSTGRES_PASSWORD = change-me # todo\n",
            )
            compose = FakeCompose(postgres_running=True, postgres_volume=True)
            code, _ = self._run(directory, compose)
            text = env_path.read_text()

        self.assertEqual(code, 0)
        ((_, _, password),) = compose.role_passwords
        self.assertEqual(
            text,
            f"{comments}DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD={password}\n"
            f"export POSTGRES_PASSWORD={password}\n",
        )

    def test_a_commented_line_does_not_set_a_key(self) -> None:
        comments = "# POSTGRES_PASSWORD=old\n#export POSTGRES_PASSWORD=old\n"
        with TemporaryDirectory() as directory:
            env_path = self._write(directory, ".env", f"DJANGO_SECRET_KEY=kept\n{comments}")
            compose = FakeCompose(postgres_running=True, postgres_volume=True)
            code, _ = self._run(directory, compose)
            text = env_path.read_text()

        self.assertEqual(code, 0)
        ((_, _, password),) = compose.role_passwords
        self.assertEqual(text, f"DJANGO_SECRET_KEY=kept\n{comments}POSTGRES_PASSWORD={password}\n")

    def _role_of(self, user_line: str, database_line: str) -> tuple[str, str]:
        """The user and the database that a rotation takes from these lines."""
        compose = FakeCompose(postgres_running=True, postgres_volume=True)
        with TemporaryDirectory() as directory:
            self._write(directory, ".env", f"{OLD_ENV}{user_line}\n{database_line}\n")
            code, _ = self._run(directory, compose, "--rotate", "POSTGRES_PASSWORD")
        self.assertEqual(code, 0)
        ((user, database, _),) = compose.role_passwords
        return user, database

    def test_the_role_and_database_are_the_ones_that_compose_reads(self) -> None:
        for form in LINE_FORMS:
            for comment in ("", " # admin"):
                with self.subTest(form=form, comment=comment):
                    role = self._role_of(
                        form.format(key="POSTGRES_USER", value="bob") + comment,
                        form.format(key="POSTGRES_DB", value="homes") + comment,
                    )
                    self.assertEqual(role, ("bob", "homes"))

    def test_only_a_line_feed_ends_the_role_and_database(self) -> None:
        for character in NOT_LINE_ENDS:
            with self.subTest(character=ascii(character)):
                role = self._role_of(
                    f"POSTGRES_USER=bob{character}b", f"POSTGRES_DB=homes{character}b"
                )
                self.assertEqual(role, (f"bob{character}b", f"homes{character}b"))

    def test_rotation_replaces_the_whole_line_up_to_the_line_feed(self) -> None:
        for character in NOT_LINE_ENDS:
            with self.subTest(character=ascii(character)), TemporaryDirectory() as directory:
                env_path = Path(directory) / ".env"
                env_path.write_text(
                    f"DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD=old{character}rest\nDEBUG=1\n",
                    encoding="utf-8",
                )
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, _ = self._run(directory, compose, "--rotate", "POSTGRES_PASSWORD")

                self.assertEqual(code, 0)
                ((_, _, password),) = compose.role_passwords
                self.assertEqual(
                    env_path.read_text(encoding="utf-8"),
                    f"DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD={password}\nDEBUG=1\n",
                )

    def test_a_comment_after_a_value_is_no_part_of_it(self) -> None:
        # What `docker compose config` 5.8.1 shows for each of these values.
        for written, value in (
            ("bob # admin", "bob"),
            ("bob  # admin", "bob"),
            ('"bob" # admin', "bob"),
            ("'bob' # admin", "bob"),
            ('"ab"#c', "ab"),
            ("ab#c", "ab#c"),
            ("'ab #c'", "ab #c"),
            ('"ab #c" # it\'s "c"', "ab #c"),
            ("#c", "#c"),
            (" # c", "# c"),
            ("ab\t#c", "ab\t#c"),
            ("ab'", "ab'"),
        ):
            with self.subTest(written=written):
                role = self._role_of(f"POSTGRES_USER={written}", f"POSTGRES_DB={written}")
                self.assertEqual(role, (value, value))

    def test_a_blank_or_placeholder_password_with_a_comment_is_filled(self) -> None:
        for written in ('""', "''", "change-me", '"change-me"'):
            with self.subTest(written=written), TemporaryDirectory() as directory:
                env_path = self._write(
                    directory,
                    ".env",
                    f"DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD={written} # todo\n",
                )
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, _ = self._run(directory, compose)

                self.assertEqual(code, 0)
                ((_, _, password),) = compose.role_passwords
                self.assertEqual(
                    env_path.read_text(),
                    f"DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD={password}\n",
                )

    def test_unknown_rotation_key_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            self._write(directory, ".env.example", EXAMPLE)
            with self.assertRaises(SystemExit):
                self._run(directory, FakeCompose(), "--rotate", "REDIS_PASSWORD")

    def _refuse(self, name: str, content: bytes, *args: str) -> str:
        """The message for a file that is not UTF-8, after checking that nothing changed."""
        compose = FakeCompose(postgres_running=True, postgres_volume=True, app_services=("web",))
        with TemporaryDirectory() as directory:
            files = {".env.example": EXAMPLE.encode(), name: content}
            for file_name, file_content in files.items():
                (Path(directory) / file_name).write_bytes(file_content)
            code, output = self._run(directory, compose, *args)
            left = {path.name: path.read_bytes() for path in Path(directory).iterdir()}

        self.assertEqual(code, 1)
        self.assertEqual(left, files)
        self.assertEqual(compose.role_passwords, [])
        self.assertEqual(compose.recreated, [])
        return output

    def test_a_file_that_is_not_utf8_is_named_with_its_first_wrong_line(self) -> None:
        latin1 = "DJANGO_SECRET_KEY=kept\n# caf\u00e9\nPOSTGRES_PASSWORD=kept\n# \u00e9\n".encode(
            "latin-1"
        )
        for case, content, line in (
            ("comment", latin1, 2),
            ("Windows line ends", latin1.replace(b"\n", b"\r\n"), 2),
            ("UTF-8 mark before it", b"\xef\xbb\xbf" + latin1, 2),
            ("UTF-16", OLD_ENV.encode("utf-16"), 1),
        ):
            for args in ((), ("--rotate",)):
                with self.subTest(case=case, args=args):
                    output = self._refuse(".env", content, *args)
                    self.assertIn(f".env is not valid UTF-8, first on line {line}.", output)
                    self.assertIn("Save the file as UTF-8 and run this again", output)
                    self.assertIn(".env is unchanged.", output)

    def test_a_password_that_is_not_utf8_is_not_shown(self) -> None:
        content = b"DJANGO_SECRET_KEY=kept\nPOSTGRES_PASSWORD=before\xe9after\n"
        files = ("-f", "docker-compose.yml", "-f", "docker-compose.prod.yml")
        output = self._refuse(".env", content, *files)

        self.assertIn("first on line 2.", output)
        for part in ("before", "after", "\u00e9", "\ufffd", "e9"):
            self.assertNotIn(part, output.lower())
        # Saving the file changes the password that Compose reads, but not the database's.
        self.assertIn(
            "`python3 scripts/env_setup.py -f docker-compose.yml -f docker-compose.prod.yml "
            "--rotate POSTGRES_PASSWORD`",
            output,
        )
        # Services that cannot read the file keep restarting, and the rotation recreates those too.
        self.assertNotIn(" up -d", output)

    def test_an_example_that_is_not_utf8_creates_nothing(self) -> None:
        output = self._refuse(".env.example", EXAMPLE.encode() + b"# caf\xe9\n")

        self.assertIn(".env.example is not valid UTF-8, first on line 7.", output)
        self.assertIn(".env was not created.", output)
        self.assertNotIn("--rotate", output)

    def test_a_complete_env_with_a_byte_order_mark_stays_as_it_is(self) -> None:
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending), TemporaryDirectory() as directory:
                original = ending.join(
                    [b"\xef\xbb\xbfPOSTGRES_PASSWORD=kept", b"DJANGO_SECRET_KEY=kept", b""]
                )
                env_path = Path(directory) / ".env"
                env_path.write_bytes(original)
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, _ = self._run(directory, compose)

                self.assertEqual(code, 0)
                self.assertEqual(env_path.read_bytes(), original)
                self.assertEqual(compose.role_passwords, [])

    def test_rotation_replaces_every_line_of_a_repeated_key(self) -> None:
        # Compose takes the last one. An earlier version left such a file after a byte order mark.
        for mark in (b"", b"\xef\xbb\xbf"):
            with self.subTest(mark=mark), TemporaryDirectory() as directory:
                env_path = Path(directory) / ".env"
                env_path.write_bytes(
                    mark + b"POSTGRES_PASSWORD=first\r\nDJANGO_SECRET_KEY=kept\r\n"
                    b"POSTGRES_PASSWORD=last\r\n"
                )
                compose = FakeCompose(postgres_running=True, postgres_volume=True)
                code, _ = self._run(directory, compose, "--rotate", "POSTGRES_PASSWORD")

                self.assertEqual(code, 0)
                ((_, _, password),) = compose.role_passwords
                line = f"POSTGRES_PASSWORD={password}\n"
                self.assertEqual(
                    env_path.read_bytes().decode(), f"{line}DJANGO_SECRET_KEY=kept\n{line}"
                )


STUB_CONFIG = '{"name": "stack", "volumes": {"pgdata": {"name": "stack_pgdata"}}}'
# Answers as Docker Compose 5.8 does, for the stack that the STUB_ variables describe.
STUB_DOCKER = r"""#!/bin/sh
echo "$*" >>"$STUB_DIR/calls"
fail() { echo "$1" >&2; exit 1; }
[ -z "${STUB_ERROR:-}" ] || case " $* " in
    *" $STUB_ERROR_AT "*) fail "$(echo "$STUB_ERROR" | sed "s|ENV_FILE|$3|")" ;;
esac
case "$*" in
    "volume ls "*)
        case "$*" in *label=*) [ -n "${STUB_LABELS:-}" ] || exit 0 ;; esac
        printf 'other-stack_pgdata\n%s\n' "${STUB_VOLUME:-}"
        exit ;;
esac
env_file="$3"
[ -f "$env_file" ] || fail "couldn't find env file: $env_file"
case "$*" in
    *docker-compose.yml*) ;;
    *docker-compose.prod.yml*) fail 'service "redis" has no image: invalid compose project' ;;
esac
grep -q '^POSTGRES_PASSWORD=.' "$env_file" || fail "POSTGRES_PASSWORD is missing a value"
case "$*" in
    *" config "*)
        case "$*" in
            *--no-env-resolution*) ;;
            *) [ -f "$STUB_DIR/.env" ] || fail "env file $STUB_DIR/.env not found" ;;
        esac
        echo 'STUB_CONFIG' ;;
    *" ps "*" --services"*)
        case "$*" in *"--status running"*) printf '%s\n' ${STUB_RUNNING:-} ;; esac
        case "$*" in *"--status restarting"*) printf '%s\n' ${STUB_RESTARTING:-} ;; esac
        case "$*" in *"--status exited"* | *" -a"*) printf '%s\n' ${STUB_STOPPED:-} ;; esac ;;
    *" ps "*postgres*) case " ${STUB_RUNNING:-} " in *" postgres "*) echo 0123 ;; esac ;;
    *" exec "*) cat >>"$STUB_DIR/sql" ;;
    *" up "*) cp "$env_file" "$STUB_DIR/env-of-up" ;;
    *) fail "unexpected: $*" ;;
esac
""".replace("STUB_CONFIG", STUB_CONFIG)


class DockerComposeTests(SimpleTestCase):
    """The script with its real DockerCompose, against a stub docker command."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.env_path = self.directory / ".env"
        (self.directory / ".env.example").write_text(EXAMPLE)
        stub = self.directory / "bin" / "docker"
        stub.parent.mkdir()
        stub.write_text(STUB_DOCKER)
        stub.chmod(0o755)

    def _run(self, *args: str, **stub: str) -> tuple[int, str]:
        out = StringIO()
        environment = {
            "PATH": f"{self.directory / 'bin'}:{os.environ['PATH']}",
            "STUB_DIR": str(self.directory),
            **stub,
        }
        with mock.patch.dict(os.environ, environment):
            code = env_setup.main(
                [
                    "--env-file",
                    str(self.env_path),
                    "--example",
                    str(self.directory / ".env.example"),
                    *args,
                ],
                out=out,
            )
        self.assertEqual(list(self.directory.glob(".env.*.tmp")), [])
        return code, out.getvalue()

    def _assert_refused(self, code: int) -> None:
        self.assertEqual(code, 1)
        self.assertEqual(self.env_path.read_text(), OLD_ENV)
        self.assertFalse((self.directory / "sql").exists())

    def test_compose_files_that_compose_rejects_leave_env_unchanged(self) -> None:
        self.env_path.write_text(OLD_ENV)
        for key in env_setup.GENERATED_KEYS:
            with self.subTest(key=key):
                code, output = self._run("-f", "docker-compose.prod.yml", "--rotate", key)
                self._assert_refused(code)
                self.assertIn("invalid compose project", output)
                self.assertIn(".env is unchanged", output)

    def test_a_missing_env_is_not_created_while_the_database_has_data(self) -> None:
        for running in ("", "postgres web"):
            with self.subTest(running=running):
                code, output = self._run(STUB_VOLUME="stack_pgdata", STUB_RUNNING=running)
                self.assertEqual(code, 1)
                self.assertFalse(self.env_path.exists())
                self.assertFalse((self.directory / "sql").exists())
                self.assertIn("stack_pgdata", output)
                self.assertIn("Put the old .env back", output)
                self.assertIn(".env was not created", output)

    def test_a_volume_without_compose_labels_counts_as_data(self) -> None:
        self.env_path.write_text(OLD_ENV)
        code, output = self._run("--rotate", STUB_VOLUME="stack_pgdata")
        self._assert_refused(code)
        self.assertIn("docker compose up -d postgres", output)

    def test_a_blank_password_is_not_filled_while_the_database_is_offline(self) -> None:
        self.env_path.write_text("DJANGO_SECRET_KEY=old-key\nPOSTGRES_PASSWORD=\n")
        code, output = self._run(STUB_VOLUME="stack_pgdata")
        self.assertEqual(code, 1)
        self.assertIn("POSTGRES_PASSWORD=\n", self.env_path.read_text())
        # Compose does not start Postgres while the password is blank.
        self.assertIn("set POSTGRES_PASSWORD=change-me in .env", output)

    def test_an_existing_volume_is_not_said_to_hold_data(self) -> None:
        # It is empty when `docker volume create` has just made it, and Postgres then takes a while.
        for text in (None, "POSTGRES_PASSWORD=\n", EXAMPLE):
            with self.subTest(text=text):
                if text is not None:
                    self.env_path.write_text(text)
                code, output = self._run(STUB_VOLUME="stack_pgdata")
                self.assertEqual(code, 1)
                self.assertNotIn("already has data", output)
                self.assertIn("already exists", output)
                self.assertEqual("there never was one" in output, text is None)
                self.assertIn("`docker compose up -d postgres --wait`", output)

    def test_a_docker_that_cannot_answer_leaves_env_unchanged(self) -> None:
        self.env_path.write_text(OLD_ENV)
        for at in ("volume ls", "config", "--services", "-q postgres"):
            with self.subTest(at=at):
                code, output = self._run("--rotate", STUB_ERROR="no daemon", STUB_ERROR_AT=at)
                self._assert_refused(code)
                self.assertIn("no daemon", output)
                self.assertIn(".env is unchanged", output)

    def test_an_unreadable_service_list_stops_before_the_role_changes(self) -> None:
        self.env_path.write_text(OLD_ENV)
        code, _ = self._run(
            "--rotate", STUB_RUNNING="postgres", STUB_ERROR="no daemon", STUB_ERROR_AT="--services"
        )
        self._assert_refused(code)

    def test_a_configuration_without_the_volume_leaves_env_unchanged(self) -> None:
        self.env_path.write_text(OLD_ENV)
        stub = self.directory / "bin" / "docker"
        for answer in ('{"name": "stack"}', "no JSON"):
            with self.subTest(answer=answer):
                stub.write_text(STUB_DOCKER.replace(STUB_CONFIG, answer))
                code, output = self._run("--rotate")
                self._assert_refused(code)
                self.assertIn("pgdata", output)

    def test_a_missing_docker_command_creates_nothing(self) -> None:
        code, output = self._run(PATH=str(self.directory))
        self.assertEqual(code, 1)
        self.assertFalse(self.env_path.exists())
        self.assertIn("docker is not installed", output)
        self.assertIn(".env was not created", output)

    def test_errors_of_compose_are_shown_without_values_of_env(self) -> None:
        self.env_path.write_text(OLD_ENV)
        # As Compose 5.8 writes them for a quote that is not closed, for a value with
        # "${KEY:?old-key}" and for a "$" in a password.
        unclosed = "failed to read ENV_FILE: line 4: unterminated quoted value \"old-key's"
        single = "failed to read ENV_FILE: line 4: unterminated quoted value 'old-key"
        required = "failed to read ENV_FILE: required variable KEY is missing a value: old-key"
        dollar = 'level=warning msg="The \\"old-key\\" variable is not set."\nno such service'
        unclosed_shown = f"{self.env_path}: line 4: unterminated"
        for error, shown in (
            (unclosed, unclosed_shown),
            (single, unclosed_shown),
            (required, f"{self.env_path}: required variable"),
            (dollar, "no such service"),
        ):
            with self.subTest(error=error):
                code, output = self._run(
                    "--rotate", "POSTGRES_PASSWORD", STUB_ERROR=error, STUB_ERROR_AT="ps"
                )
                self._assert_refused(code)
                self.assertIn(shown, output)
                self.assertNotIn("old-key", output)

    def test_a_new_install_gets_its_env(self) -> None:
        for text in (None, "POSTGRES_PASSWORD=\n", "POSTGRES_PASSWORD=change-me\n"):
            with self.subTest(text=text):
                self.env_path.unlink(missing_ok=True)
                if text is not None:
                    self.env_path.write_text(text)
                code, output = self._run()
                values = env_setup.parse_values(self.env_path.read_text())
                self.assertEqual(code, 0, output)
                for key in env_setup.GENERATED_KEYS:
                    self.assertGreaterEqual(len(values[key]), 40)
                    self.assertNotIn(values[key], output)

    def test_rotation_reaches_the_running_database_and_services(self) -> None:
        self.env_path.write_text(OLD_ENV)
        code, output = self._run(
            "--rotate", STUB_VOLUME="stack_pgdata", STUB_RUNNING="postgres redis web worker"
        )
        password = env_setup.parse_values(self.env_path.read_text())["POSTGRES_PASSWORD"]
        self.assertEqual(code, 0, output)
        self.assertNotEqual(password, "old-pw")
        self.assertIn(f"PASSWORD '{password}'", (self.directory / "sql").read_text())
        calls = (self.directory / "calls").read_text()
        self.assertIn(f"--env-file {self.env_path} up -d --no-deps web worker\n", calls)
        self.assertNotIn(password, calls + output)
        self.assertEqual((self.directory / "env-of-up").read_text(), self.env_path.read_text())

    def test_rotation_reaches_services_that_keep_restarting_and_no_stopped_ones(self) -> None:
        stack = {"STUB_VOLUME": "stack_pgdata", "STUB_RUNNING": "postgres redis web"}
        for case, worker, services in (
            ("restarting", {"STUB_RESTARTING": "worker"}, "web worker"),
            ("stopped", {"STUB_STOPPED": "worker"}, "web"),
        ):
            for option in ((), ("--no-restart",)):
                with self.subTest(worker=case, option=option):
                    self.env_path.write_text(OLD_ENV)
                    (self.directory / "calls").unlink(missing_ok=True)
                    code, output = self._run("--rotate", *option, **stack, **worker)
                    calls = (self.directory / "calls").read_text()

                    self.assertEqual(code, 0, output)
                    command = f"up -d --no-deps {services}\n"
                    self.assertEqual(command in output, bool(option))
                    self.assertEqual(command in calls, not option)
                    self.assertEqual(" up " in calls, not option)

    def test_a_locale_that_is_not_utf8_keeps_the_text_of_env(self) -> None:
        self.env_path.write_text("# caf\u00e9\n" + OLD_ENV, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, _SCRIPT, "--env-file", self.env_path, "--rotate"],
            env={
                "PATH": f"{self.directory / 'bin'}:{os.environ['PATH']}",
                "STUB_DIR": str(self.directory),
                "LC_ALL": "C",
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
            },
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.env_path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# caf\u00e9\nDJANGO_SECRET_KEY="))
        self.assertNotIn("old-", text)
