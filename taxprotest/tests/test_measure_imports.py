"""The commands in scripts/measure_imports, which time an import on real files.

Every import runs here on small files with its marks set, so a change of the code that a mark names
fails a test, and not a measurement of an hour.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
import tempfile
import zipfile
from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

from django.db import connection
from django.db.backends.utils import CursorWrapper
from django.test import SimpleTestCase, TransactionTestCase
from psycopg2 import errors

from counties.brazoria.tests import helpers as brazoria_files
from counties.brazos.management.commands.import_brazos_assessment_history import (
    Command as BrazosHistory,
)
from counties.brazos.tests.test_bcad_archives import BcadArchiveTestCase
from counties.common import candidate_lifecycle
from counties.common.candidate_staging import staged_candidate_schema
from counties.common.models import ImportCandidate
from counties.harris.etl_pipeline.completeness import CompletenessReport
from counties.harris.tests import hcad_imports, jur_exempt_sources

_FOLDER = Path(__file__).resolve().parents[2] / "scripts" / "measure_imports"
with patch.object(sys, "path", [str(_FOLDER), *sys.path]):
    harness = importlib.import_module("harness")
    COUNTIES = {name: importlib.import_module(name) for name in ("harris", "brazos", "brazoria")}

PARCEL = {"prop_id": brazoria_files.PROP}


class GroupTests(SimpleTestCase):
    """The groups of issue #707, section 1, from times that a person can add up."""

    def test_a_staged_load_lasts_to_the_last_write_before_the_counts(self):
        recording = harness.Recording(
            whole=100.0,
            calls=[
                ("Copy", "", harness.UNPACK, 12.0, 14.0),
                ("Check the layer", "", None, 30.0, 40.0),
                ("Read the layer", "", harness.MAP, 31.0, 35.0),
                ("Load the roll", "", harness.LOAD, 40.0, 60.0),
                ("Load the layer", "", harness.LOAD, 61.0, 70.0),
                ("Read the layer", "", harness.MAP, 62.0, 65.0),
            ],
            statements=[(5.0, 6.0), (50.0, 60.0), (70.0, 73.0), (74.0, 78.0), (90.0, 95.0)],
            # The last is the publication, after the tables were staged.
            writes=[(5.0, 6.0), (50.0, 60.0), (70.0, 73.0), (90.0, 95.0)],
            staged=(10.0, 80.0),
        )

        groups = harness.grouped(recording, load_ends_with_last_write=True)

        self.assertEqual(
            vars(groups),
            {
                "checking": 24.0,  # 10 to 40, less 2 of copying and 4 of the layer
                "loading": 33.0,  # 40 to 73
                "loading_in_database": 13.0,
                "maps": 7.0,
                "maps_in_load": 3.0,
                "whole": 100.0,
                "unpacking": 2.0,
                "rest": 37.0,  # 0 to 10 and 73 to 100
            },
        )

    def test_a_history_load_is_the_sum_of_its_years(self):
        recording = harness.Recording(
            whole=50.0,
            calls=[
                ("Unpack", "2025", harness.UNPACK, 0.0, 5.0),
                ("Store", "2025", harness.LOAD, 15.0, 20.0),
                ("Unpack", "2026", harness.UNPACK, 20.0, 24.0),
                ("Store", "2026", harness.LOAD, 32.0, 40.0),
                ("Remove", "", harness.UNPACK, 45.0, 47.0),
            ],
            statements=[(16.0, 19.0), (33.0, 34.0)],
            writes=[(16.0, 19.0), (33.0, 34.0)],
        )

        groups = harness.grouped(recording, load_ends_with_last_write=False)

        self.assertEqual(
            (groups.checking, groups.loading, groups.loading_in_database),
            (18.0, 13.0, 4.0),
        )
        self.assertEqual((groups.unpacking, groups.rest), (11.0, 8.0))

    def test_an_import_without_a_load_has_no_groups(self):
        with self.assertRaisesMessage(harness.Refused, "marked as its load"):
            harness.grouped(harness.Recording(whole=9.0), load_ends_with_last_write=False)


class DiskSpaceTests(SimpleTestCase):
    """Two places can be one disk although their device numbers differ, as in a Linux container."""

    def check(self, *, total: int = 100, free: float = 10) -> None:
        """Ask for 6 GiB at each of two places. ``/`` has 10 of 100 GiB free."""
        root, other = Path("/"), Path("/dev/shm")
        self.assertNotEqual(root.stat().st_dev, other.stat().st_dev)
        usage = namedtuple("usage", "total used free")
        disks = {
            root: usage(100 * harness.GIB, 0, 10 * harness.GIB),
            other: usage(total * harness.GIB, 0, int(free * harness.GIB)),
        }
        needs = [(place, 6 * harness.GIB, "a part") for place in (root, other)]
        with patch("shutil.disk_usage", disks.__getitem__), redirect_stdout(StringIO()):
            harness._refuse_a_full_disk(needs)

    def test_needs_on_one_disk_are_added_up(self):
        # Another program can write between the two readings.
        for free in (10, 10.5, 9.5):
            with (
                self.subTest(free=free),
                self.assertRaisesRegex(harness.Refused, r"12\.0 GiB needed .* 10\.0 GiB free"),
            ):
                self.check(free=free)

    def test_needs_on_two_disks_are_not(self):
        self.check(total=200)
        self.check(free=50)


class KeptDatabaseTests(SimpleTestCase):
    def test_a_database_that_is_being_dropped_is_not_listed(self):
        # PostgreSQL gives no size for it while another session drops it.
        rows = [("kept", 5), ("going", None)]
        with patch.object(harness, "_query", return_value=rows):
            self.assertEqual(harness._databases(None), {"kept": 5})


class RecordedImportTests(TransactionTestCase):
    """Each import of each county, in this process, on files that it can publish."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sources = self.root / "sources"
        self.sources.mkdir()
        self.enterContext(redirect_stdout(StringIO()))
        self.addCleanup(self._drop_candidate_schemas)

    @staticmethod
    def _drop_candidate_schemas():
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.all():
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')

    def record(self, county: str, name: str, *arguments: str) -> dict:
        """Run the import on ``self.sources`` as its own process does, and return its result."""
        chosen = COUNTIES[county].IMPORTS[name]
        parser = argparse.ArgumentParser()
        chosen.add_arguments(parser)
        options = parser.parse_args(arguments)
        for file in chosen.files(options):
            if (self.sources / file.name).is_file():
                place = self.root / "downloads" / file.place
                place.parent.mkdir(parents=True, exist_ok=True)
                place.write_bytes((self.sources / file.name).read_bytes())
        (self.root / "extracted").mkdir()
        environment = chosen.environment(options, self.root)
        folders = {name: value for name, value in environment.items() if name.endswith("_DIR")}
        with self.settings(**folders), patch.dict(os.environ, environment):
            result = harness.run_and_record(chosen, options)
        self.assert_adds_up(result["groups"])
        return result

    def assert_adds_up(self, groups: dict) -> None:
        parts = [groups[name] for name in ("checking", "loading", "unpacking", "rest")]
        parts.append(groups["maps"] - groups["maps_in_load"])
        self.assertAlmostEqual(sum(parts), groups["whole"])
        for name in ("checking", "loading", "loading_in_database", "unpacking", "rest"):
            self.assertGreater(groups[name], 0, name)

    def assert_counts_the_layer(self, result: dict) -> None:
        """The layer is read before the load and in it, and copied within the first reading."""
        calls = [call for call in result["calls"] if call[2] == harness.MAP]
        reads = [call for call in calls if call[0] == "Read the parcel layer"]
        ((_, _, _, start, end),) = (call for call in calls if call[0] == "Copy the parcel layer")
        self.assertEqual(len(reads), 2)
        self.assertTrue(reads[0][3] <= start < end <= reads[0][4])
        self.assertGreater(result["groups"]["maps_in_load"], 0)

    def zip_members(self, name: str, members: dict[str, str]) -> None:
        path = self.sources / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for member, text in members.items():
                archive.writestr(member, text)

    def stage_brazos(self) -> None:
        files = BcadArchiveTestCase()
        files.downloads = self.sources
        files.stage_cad("", assessed=250000)
        files.stage_gis("Parcels.shp")

    def stage_brazoria(self) -> None:
        brazoria_files.write_cad_archive(self.sources / "brazoria_certified_2026.zip")
        brazoria_files.write_parcel_zip(self.sources / "brazoria_parcels_w_owner.zip", [PARCEL])

    def test_brazos_property(self):
        self.stage_brazos()
        result = self.record("brazos", "property", "--year=2026")
        self.assertEqual(result["operation"]["status"], "published")
        self.assert_counts_the_layer(result)

    def test_brazoria_property(self):
        self.stage_brazoria()
        result = self.record("brazoria", "property", "--year=2026")
        self.assertEqual(result["operation"]["status"], "published")
        self.assert_counts_the_layer(result)

    def test_brazos_history_loads_every_account(self):
        self.stage_brazos()
        result = self.record("brazos", "history", "--start-year=2026", "--end-year=2026")
        self.assertEqual(result["operation"]["rows"], {"2026": 1})
        self.assertIn("2026", [label for stage, label, *_ in result["calls"] if stage == "Store"])

    def test_brazoria_history_loads_every_account(self):
        self.stage_brazoria()
        result = self.record("brazoria", "history", "--start-year=2026", "--end-year=2026")
        self.assertEqual(result["operation"]["rows"], {"2026": 1})

    def test_a_history_command_that_still_has_the_option_gets_it(self):
        """A command from before #728 refuses an empty database without ``--all-accounts``."""
        add_arguments = BrazosHistory.add_arguments

        def with_the_option(command, parser):
            add_arguments(command, parser)
            parser.add_argument("--all-accounts", action="store_true")

        self.stage_brazos()
        with (
            patch.object(BrazosHistory, "add_arguments", with_the_option),
            redirect_stdout(StringIO()) as printed,
        ):
            self.record("brazos", "history", "--start-year=2026", "--end-year=2026")
        self.assertIn("--end-year=2026 --all-accounts\n", printed.getvalue())

    def test_harris_property(self):
        accounts = hcad_imports.FOUR_HOMES
        for name, content in (
            ("Real_acct_owner.zip", hcad_imports.owners_zip(2026, *accounts)),
            ("Real_building_land.zip", hcad_imports.buildings_zip(2026, *accounts)),
            ("Parcels.zip", hcad_imports.parcels_zip(*accounts)),
        ):
            (self.sources / name).write_bytes(content)
        # The small files hold none of the optional facts that completeness counts.
        with patch(
            "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
            return_value=CompletenessReport(lines=(), failures=()),
        ):
            result = self.record("harris", "property", "--year=2026")
        self.assertEqual(result["operation"]["status"], "published")
        self.assert_counts_the_layer(result)

    def test_harris_history(self):
        header = "acct\tyr\tassessed_val\ttot_appr_val\ttot_mkt_val\n"
        for year in (2025, 2026):
            row = f"0010010000001\t{year}\t250000\t240000\t250000\n"
            self.zip_members(f"{year}/Real_acct_owner.zip", {"real_acct.txt": header + row})
        result = self.record("harris", "history", "--start-year=2025", "--end-year=2026")
        self.assertEqual(set(result["operation"]["rows"].values()), {1})
        self.assertEqual(len(result["operation"]["rows"]), 2)
        # Each year is stored, and its unpacked files are removed, before the next one is unpacked.
        stages = [(stage, label) for stage, label, *_ in result["calls"]]
        year_by_year = [
            step
            for year in ("2025", "2026")
            for step in (
                ("Unpack", ""),
                ("Read and store", year),
                ("Remove the unpacked files", ""),
            )
        ]
        first = stages.index(("Unpack", ""))
        self.assertEqual(stages[first : first + 6], year_by_year)

    def test_harris_exemptions(self):
        jur_exempt_sources.write_archive(self.sources / "Real_jur_exempt.zip", "loaded")
        result = self.record("harris", "exemptions", "--year=2025", "--all-accounts")
        self.assertEqual(result["operation"]["status"], "completed")

    def test_the_code_is_as_before_when_a_run_ends(self):
        self.stage_brazos()
        self.record("brazos", "history", "--start-year=2026", "--end-year=2026")
        self.assertIs(candidate_lifecycle.staged_candidate_schema, staged_candidate_schema)
        self.assertNotIn("copy_expert", vars(CursorWrapper))

    def test_a_mark_that_the_import_never_reaches_refuses_the_numbers(self):
        self.stage_brazos()
        history = COUNTIES["brazos"].IMPORTS["history"]
        extra = harness.Mark("Read the map", ("geopandas:read_file",), harness.MAP)
        changed = argparse.Namespace(**{**vars(history), "marks": (*history.marks, extra)})
        with (
            patch.dict(COUNTIES["brazos"].IMPORTS, history=changed),
            self.assertRaisesMessage(harness.Refused, "never reached: Read the map"),
        ):
            self.record("brazos", "history", "--start-year=2026", "--end-year=2026")

    def test_a_mark_that_names_nothing_refuses_the_run(self):
        mark = harness.Mark("Load", ("counties.gone:load", "geopandas:gone"), harness.LOAD)
        with (
            self.assertRaisesMessage(harness.Refused, "counties.gone:load, geopandas:gone"),
            harness.Recorder([mark], ["data_x"]).recording(),
        ):
            self.fail("The import ran without its mark")


class CommandTests(TransactionTestCase):
    """The command itself, with its database, its copies and its own process for the import."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sources = self.root / "sources"
        self.sources.mkdir()
        brazoria_files.write_cad_archive(self.sources / "brazoria_certified_2026.zip")
        # Pytest is process 1 in each container, and runs of several share the server.
        self.name = f"measure_test_{uuid4().hex}"
        settings = connection.settings_dict
        self.address = (
            f"postgresql://{settings['USER']}:{settings['PASSWORD']}@{settings['HOST']}:"
            f"{settings['PORT'] or 5432}/{settings['NAME']}"
        )
        # CI starts the server with another password than scripts/dc does.
        self.enterContext(patch.object(harness, "DC_PASSWORD", settings["PASSWORD"]))
        # Other runs share this server.
        self.create_database = harness._create_database
        self.create = self.enterContext(
            patch.object(harness, "_create_database", wraps=harness._create_database)
        )
        self.addCleanup(self.manage_databases, "drop", self.name)

    def manage_databases(self, *arguments: str) -> tuple[int, str]:
        return self._run(harness._manage_databases, "harness.py", *arguments)

    def measure(self, *arguments: str, import_name: str = "history") -> tuple[int, str]:
        county = COUNTIES["brazoria"]
        years = {"history": ["--start-year=2026", "--end-year=2026"], "property": ["--year=2026"]}
        return self._run(
            lambda: county.main(county.IMPORTS),
            "brazoria.py",
            import_name,
            *years[import_name],
            f"--sources={self.sources}",
            f"--work-dir={self.root / 'work'}",
            *arguments,
        )

    def _run(self, command, script: str, *arguments: str) -> tuple[int, str]:
        output = StringIO()
        with (
            patch.object(sys, "argv", [str(_FOLDER / script), *arguments]),
            patch.dict(os.environ, DATABASE_URL=self.address),
            patch("signal.signal"),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            status = command()
        return status, output.getvalue()

    def assert_nothing_left(self) -> None:
        work = self.root / "work"
        self.assertEqual(list(work.iterdir()) if work.exists() else [], [])
        listed = self.manage_databases("list")[1]
        for call in self.create.call_args_list:
            self.assertNotIn(call.args[1], listed)

    def test_a_run_reports_the_groups_and_keeps_only_the_named_database(self):
        status, output = self.measure("--allow-fsync-off", f"--keep-database={self.name}")

        self.assertEqual(status, 0, output)
        for text in (
            "Reading and checking the files",
            "First staged write to last index built",
            "Reading the map files",
            "Whole import",
            "rows by year: {'2026': 1}",
        ):
            self.assertIn(text, output)
        # Python and Django alone take more than 40 MiB, and no small import takes 4 GiB.
        peak = int(output.split("Peak resident memory, MiB")[1].split()[0])
        self.assertTrue(40 < peak < 4096, peak)
        self.assertEqual(list((self.root / "work").iterdir()), [])
        self.assertIn(self.name, self.manage_databases("list")[1])
        self.assertEqual(self.measure("--allow-fsync-off", f"--keep-database={self.name}")[0], 1)

        # Its homes and rows are there for a run that starts from it.
        copied = self.measure("--allow-fsync-off", f"--start-from={self.name}")
        self.assertEqual(copied[0], 0, copied[1])

        self.assertEqual(self.manage_databases("drop", self.name)[0], 0)
        self.assert_nothing_left()

    def test_the_printed_drop_command_goes_to_the_server_that_has_the_database(self):
        ask = harness._query
        for fsync, command in (
            ("on", "Drop it with: TAXPROTEST_DC_FSYNC=on scripts/dc python scripts/"),
            ("off", "Drop it with: scripts/dc python scripts/"),
        ):

            def query(server, sql, *parameters, fsync=fsync):
                return [(fsync,)] if sql == "SHOW fsync" else ask(server, sql, *parameters)

            with (
                self.subTest(fsync=fsync),
                patch.object(harness, "_query", query),
                # Neither the migrations nor the import matter here.
                patch("subprocess.run"),
                patch.object(harness, "_run_import", return_value=(1, 0)),
            ):
                output = self.measure("--allow-fsync-off", f"--keep-database={self.name}")[1]
                self.assertEqual(self.manage_databases("drop", self.name)[0], 0)
                self.assertIn(f"{command}measure_imports/harness.py drop {self.name}", output)

    def test_two_runs_of_one_second_get_a_database_each(self):
        with (
            patch("time.time", return_value=1_800_000_000),
            patch("subprocess.run"),
            patch.object(harness, "_run_import", return_value=(1, 0)),
        ):
            self.measure("--allow-fsync-off")
            self.measure("--allow-fsync-off")
        names = [call.args[1] for call in self.create.call_args_list]
        self.assertEqual(len(names), 2)
        self.assertNotEqual(*names)

    def test_a_name_that_another_run_takes_first_stays_with_that_run(self):
        create = self.create_database

        def create_second(server, name, *, start_from):
            create(server, name, start_from=start_from)
            create(server, name, start_from=start_from)

        def create_at_the_same_time(server, name, *, start_from):
            create(server, name, start_from=start_from)
            raise errors.UniqueViolation("pg_database_datname_index")

        for lose in (create_second, create_at_the_same_time):
            with self.subTest(lose.__name__):
                self.create.side_effect = lose
                status, output = self.measure("--allow-fsync-off", f"--keep-database={self.name}")

                self.assertEqual(status, 1)
                self.assertIn(f"Another run has just created the database {self.name}.", output)
                self.assertIn(self.name, self.manage_databases("list")[1])
                self.assertEqual(list((self.root / "work").iterdir()), [])
                self.assertEqual(self.manage_databases("drop", self.name)[0], 0)

    def test_a_failed_import_reports_no_numbers_and_leaves_nothing(self):
        archive = self.sources / "brazoria_certified_2026.zip"
        archive.unlink()
        brazoria_files.write_cad_archive(archive, year=2025)
        brazoria_files.write_parcel_zip(self.sources / "brazoria_parcels_w_owner.zip", [PARCEL])

        status, output = self.measure("--allow-fsync-off", import_name="property")

        self.assertEqual(status, 1)
        self.assertIn("No numbers: the import's process ended with exit status 1", output)
        self.assert_nothing_left()

    def test_it_refuses_a_disk_without_room(self):
        usage = namedtuple("usage", "total used free")
        with patch("shutil.disk_usage", return_value=usage(10**12, 10**12 - 1000, 1000)):
            status, output = self.measure("--allow-fsync-off")
        self.assertEqual(status, 1)
        self.assertRegex(
            output, r"Not enough disk space at .*: \d+\.\d GiB needed \(.*zips.*GiB free"
        )
        self.create.assert_not_called()

    def test_it_refuses_a_server_that_is_not_the_development_one(self):
        live = urlparse(self.address)._replace(netloc="taxprotest:secret@postgres:5432").geturl()
        self.address, address = live, self.address
        self.assertIn("only against the development Postgres", self.measure()[1])
        self.assertIn("only against the development Postgres", self.manage_databases("list")[1])
        self.address = address

    def test_it_refuses_a_server_that_does_not_wait_for_the_disk(self):
        with connection.cursor() as cursor:
            cursor.execute("SHOW fsync")
            if cursor.fetchone()[0] == "on":
                self.skipTest("This server waits for the disk")
        self.assertIn("TAXPROTEST_DC_FSYNC=on", self.measure()[1])

    def test_it_names_the_files_that_are_missing(self):
        status, output = self.measure("--allow-fsync-off", "--start-year=2025")
        self.assertEqual(status, 1)
        self.assertIn(f"Not in {self.sources}: brazoria_certified_2025.zip.", output)

    def test_it_drops_no_database_that_it_did_not_create(self):
        name = connection.settings_dict["NAME"]
        status, output = self.manage_databases("drop", name)
        self.assertEqual(status, 1)
        self.assertIn(f"No database {name} that this tool created", output)
