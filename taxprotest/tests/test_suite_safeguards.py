"""What the root conftest.py does for every test.

No internet, no state left for later tests, own import folders, --clock-ahead, --shard, the slowest
files, and reports that a parallel run can send.

Each case runs pytest on a small test file of its own under a copy of that conftest.py, because
the safeguards act on a whole run, from before its test modules are imported.
"""

import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]


def run_files(files: dict[str, str], *options: str) -> subprocess.CompletedProcess[str]:
    """Run ``files``, test files by their names, with pytest."""
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / "conftest.py").write_text((ROOT / "conftest.py").read_text())
        for name, source in files.items():
            (Path(directory) / name).write_text(source)
        environment = os.environ | {
            "PYTHONPATH": str(ROOT),
            "DJANGO_SETTINGS_MODULE": "taxprotest.settings",
        }
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", *options],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )


def run_tests(source: str, *options: str) -> str:
    """Run ``source`` as a test file and return what pytest printed."""
    return run_files({"test_sample.py": source}, *options).stdout


class InternetTests(TestCase):
    def test_a_test_that_reaches_the_internet_fails_and_a_local_one_passes(self):
        output = run_tests("""
import socket
import unittest


def look_up(host):
    return socket.getaddrinfo(host, 80)


def look_up_and_hide_the_error(host):
    try:
        look_up(host)
    except Exception:
        pass


look_up_and_hide_the_error("import.example.com")


def test_first():
    pass


def test_public_name():
    look_up("hcad.example.com")


def test_public_address():
    look_up("8.8.8.8")


def test_hidden_error():
    look_up_and_hide_the_error(b"hidden.example.com")


def test_the_one_after():
    pass


def test_local():
    look_up("localhost")
    look_up("127.0.0.1")
    look_up("::1")
    look_up("10.0.0.5")
    look_up(None)


class ClassSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        look_up("setup.example.com")

    def test_nothing(self):
        pass


def test_after_class_setup():
    pass


class ClassTeardown(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        look_up_and_hide_the_error("teardown.example.com")

    def test_nothing(self):
        pass


def test_after_class_teardown():
    pass


class FailingTeardown(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        look_up("failing.example.com")

    def test_nothing(self):
        pass


def test_after_failing_teardown():
    pass
""")

        self.assertIn("ERROR test_sample.py::test_first", output)
        self.assertIn("first test tried to reach import.example.com. Fake the request", output)
        self.assertIn("FAILED test_sample.py::test_public_name", output)
        self.assertIn("FAILED test_sample.py::test_public_address", output)
        self.assertIn("ERROR test_sample.py::test_hidden_error", output)
        self.assertIn("tried to reach b'hidden.example.com'. Fake the request", output)
        self.assertIn("ERROR test_sample.py::ClassSetup::test_nothing", output)
        self.assertIn("ERROR test_sample.py::ClassTeardown::test_nothing", output)
        self.assertIn("tried to reach teardown.example.com. Fake the request", output)
        self.assertIn("ERROR test_sample.py::FailingTeardown::test_nothing", output)
        self.assertIn('>       look_up("failing.example.com")', output, "Its traceback is kept.")
        for innocent in (
            "test_the_one_after",
            "test_local",
            "test_after_class_setup",
            "test_after_class_teardown",
            "test_after_failing_teardown",
        ):
            self.assertIn(f"PASSED test_sample.py::{innocent}", output)
            self.assertNotIn(f"ERROR test_sample.py::{innocent}", output)

    def test_a_test_file_that_reaches_the_internet_when_imported_fails(self):
        output = run_tests("""
import socket

socket.getaddrinfo("import.example.com", 80)


def test_nothing():
    pass
""")

        self.assertIn("ERROR test_sample.py", output)
        self.assertIn("A test tried to reach import.example.com. Fake the request", output)
        self.assertNotIn("passed", output)


class LeftStateTests(TestCase):
    def test_a_test_that_leaves_a_context_variable_set_fails_and_the_next_one_passes(self):
        output = run_tests("""
import sys
from contextvars import ContextVar

from counties.common.import_source_digests import _DIGESTS, digest_once

OF_A_TEST = ContextVar("of_a_test", default=None)
sys.modules["counties.sample.tests.test_sample"] = sys.modules[__name__]


def test_leaves_it_set():
    _DIGESTS.set({})


def test_the_one_after():
    assert _DIGESTS.get() is None


def test_closed_out_of_order():
    first, second = digest_once(), digest_once()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    second.__exit__(None, None, None)


def test_puts_it_back():
    with digest_once():
        pass


def test_sets_one_that_is_not_the_apps():
    OF_A_TEST.set(1)
""")

        name = "counties.common.import_source_digests._DIGESTS"
        for guilty in ("test_leaves_it_set", "test_closed_out_of_order"):
            self.assertIn(f"ERROR test_sample.py::{guilty} - Failed: This test", output)
        self.assertEqual(output.count(f"left {name} set for the tests after it"), 2, output)
        for innocent in (
            "test_the_one_after",
            "test_puts_it_back",
            "test_sets_one_that_is_not_the_apps",
        ):
            self.assertIn(f"PASSED test_sample.py::{innocent}", output)
            self.assertNotIn(f"ERROR test_sample.py::{innocent}", output)


class ParallelReportTests(TestCase):
    def test_a_text_that_is_not_valid_utf_8_reaches_the_main_process(self):
        """Without help it ends the run: "strings must be utf-8 encodable"."""
        output = run_tests(
            r"""
import logging
import time
import unittest
import warnings
from collections import namedtuple

Point = namedtuple("Point", "x y")


def test_warns_of_it():
    warnings.warn("warned of caf\udce9.zip")


class PathWarning(UserWarning):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def __str__(self):
        return f"own text for {self.path}"


def test_warns_with_a_text_of_its_own():
    warnings.warn(PathWarning("caf\udce9.zip"))


def test_warns_with_a_named_tuple():
    warnings.warn(UserWarning(time.gmtime(0), Point(1, 2)))


def test_logs_it():
    logging.getLogger("sample").warning("logged caf\udce9.zip")


class Fails(unittest.TestCase):
    def test_fails_with_it(self):
        self.fail("failed for caf\udce9.zip")

    def test_fails_in_a_subtest(self):
        with self.subTest(name="caf\udce9.zip"):
            self.fail("subtest failed")


def test_the_one_after():
    pass
""",
            "-n",
            "2",
        )

        self.assertNotIn("INTERNALERROR", output)
        self.assertIn(r"logged caf\udce9.zip", output)
        self.assertIn(r"warned of caf\udce9.zip", output)
        self.assertIn(r"own text for caf\udce9.zip", output)
        self.assertIn("Point(x=1, y=2)", output)
        self.assertIn(r"failed for caf\udce9.zip", output)
        self.assertIn("test_the_one_after", output)
        self.assertRegex(output, r"[23] failed, [56] passed")


class ImportFolderTests(TestCase):
    def test_no_setting_names_a_folder_of_this_checkout(self):
        output = run_tests("""
from pathlib import Path

from django.conf import settings

from taxprotest.runtime_paths import resolve_runtime_paths

COUNTIES = list(resolve_runtime_paths(settings.BASE_DIR))
CHECKOUT = {str(path) for county in COUNTIES for path in (county.root, *county.all_dirs())}


def settings_in_the_checkout():
    return [
        name
        for name in dir(settings)
        if name.isupper() and any(path in repr(getattr(settings, name)) for path in CHECKOUT)
    ]


AT_IMPORT = settings_in_the_checkout()


def test_folders():
    print("at import", AT_IMPORT)
    print("in a test", settings_in_the_checkout())
    print("folder", settings.HCAD_DOWNLOAD_DIR)
    Path(settings.HCAD_DOWNLOAD_DIR).mkdir(parents=True)
""")

        self.assertIn("PASSED test_sample.py::test_folders", output)
        self.assertIn("at import []", output)
        self.assertIn("in a test []", output)
        folder = next(line for line in output.splitlines() if line.startswith("folder "))
        self.assertFalse(Path(folder.removeprefix("folder ")).exists(), "It goes with the run.")


class ClockAheadTests(TestCase):
    source = """
import time
from datetime import UTC, date, datetime

from django.utils import timezone

AT_IMPORT = datetime.now(UTC)


def test_dates():
    print("import", AT_IMPORT.date())
    print("today", date.today())
    print("django", timezone.now().date())
    print("time", datetime.fromtimestamp(time.time(), UTC).date())
"""

    def dates(self, *options: str) -> dict[str, date]:
        lines = [line.split() for line in run_tests(self.source, *options).splitlines()]
        return {
            words[0]: date.fromisoformat(words[1])
            for words in lines
            if len(words) == 2 and words[0] in {"import", "today", "django", "time"}
        }

    def test_every_clock_moves_by_the_days_asked_for(self):
        # Compared with each other, not with this process, whose own clock can be ahead.
        now, later = self.dates(), self.dates("--clock-ahead", "200")

        self.assertEqual(set(now), {"import", "today", "django", "time"})
        self.assertEqual(set(later), set(now))
        for name in now:
            # Midnight can pass between the two runs.
            self.assertIn((later[name] - now[name]).days, (200, 201), name)


class ShardTests(TestCase):
    #: Tests per file. The largest has as many as the others together.
    sizes = {"test_a.py": 1, "test_b.py": 2, "test_c.py": 2, "test_d.py": 1, "test_e.py": 6}
    files = {
        name: "".join(f"def test_{number}(): pass\n" for number in range(size))
        for name, size in sizes.items()
    }

    def passed(self, *options: str) -> list[str]:
        result = run_files(self.files, *options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return sorted(
            line.removeprefix("PASSED ")
            for line in result.stdout.splitlines()
            if line.startswith("PASSED ")
        )

    def test_the_shards_together_run_every_test_once_and_keep_a_file_whole(self):
        everything = self.passed()
        self.assertEqual(len(everything), sum(self.sizes.values()))
        for count in (2, 3):
            with self.subTest(shards=count):
                shards = [self.passed("--shard", f"{index}/{count}") for index in range(count)]

                self.assertEqual(sorted(sum(shards, [])), everything)
                files = [{test.partition("::")[0] for test in shard} for shard in shards]
                self.assertEqual(sum(map(len, files)), len(self.sizes), "a file is in two shards")

    def test_the_shards_have_about_as_many_tests_each(self):
        sizes = [len(self.passed("--shard", f"{index}/2")) for index in range(2)]

        self.assertEqual(sizes, [6, 6])

    def test_parallel_workers_run_the_same_shard(self):
        parallel = self.passed("--shard", "1/2", "-n", "2", "--dist", "loadfile")

        self.assertEqual(parallel, self.passed("--shard", "1/2"))

    def test_a_shard_that_does_not_exist_or_has_no_test_fails(self):
        for shard in ("2/2", "-1/2", "1"):
            with self.subTest(shard=shard):
                result = run_files(self.files, f"--shard={shard}")
                self.assertEqual(result.returncode, 4, result.stdout)
                self.assertIn("such as 0/3 for the first of three", result.stderr)

        empty = run_files(self.files, "--shard", "5/6")
        self.assertEqual(empty.returncode, 5, empty.stdout)


class SlowestFilesTests(TestCase):
    source = """
import time
import unittest


class Slow(unittest.TestCase):
    def setUp(self):
        time.sleep(0.2)

    def test_with_subtests(self):
        for number in range(3):
            with self.subTest(number=number):
                time.sleep(0.2)
"""

    def seconds(self, *options: str) -> float | None:
        found = re.search(r"^ *([0-9.]+)s test_sample\.py$", run_tests(self.source, *options), re.M)
        return float(found[1]) if found else None

    def test_a_run_that_lists_slow_tests_lists_the_time_of_each_file_too(self):
        for options in ((), ("-n", "2", "--dist", "loadfile")):
            with self.subTest(options=options):
                seconds = self.seconds("--durations=5", *options)

                assert seconds is not None
                # Setup and test. With the subtests counted again it would be 1.4 or more.
                self.assertGreaterEqual(seconds, 0.8)
                self.assertLess(seconds, 1.3)

    def test_another_run_does_not(self):
        self.assertIsNone(self.seconds())
