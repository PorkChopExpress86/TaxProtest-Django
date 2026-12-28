"""Run a real Harris import in a test: a fake HCAD site, files to serve or place, and test cases.

Start here to reproduce an import fault or to test an import. The cases build on each other:

- ``DefaultImportYearTestCase`` serves ``site``, gives each test folders of its own, runs commands
  (``call``) and tasks (``run_task``), and recovers. ``publish(2026)`` publishes a first dataset.
  Without one, an import is held for review.
- ``UnrecordedYearTestCase`` adds ``run_command``, which returns the operation, and the warnings
  about a file's year.
- ``MixedYearTestCase`` restores and applies recoveries, and changes what a candidate recorded.
- ``RecoveredFilesTestCase`` in ``hcad_releases`` has whole releases, whose values name the files
  that an import loaded.

Values and living areas differ between years, and so do parcel places in ``MixedYearTestCase``, so
a published one names the year of the file it came from. What the files of a test must keep to:

- ``place`` puts a zip in the download folder. An import with ``KEPT`` (``--skip-download``) uses
  it, unless a later import kept another zip of that source.
- A file placed in the extracted folder is used with ``--skip-extract``, unless a later import kept
  other extracted files of that source. If the import also has the source's zip, it fails unless
  the zip holds the same file. That zip can be one in the download folder, one that an earlier
  import kept, as ``publish`` does, or without ``KEPT`` the one that the import downloads.
- A building source has one ``fixtures.txt`` and at most one ``structural_elem1.txt``. A second one
  of either, in a folder below it too, fails the import.
- Where there is an ``extra_features_detail*.txt``, ``extra_features.txt`` is not read.
"""

from __future__ import annotations

import io
import os
import tempfile
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from email.utils import format_datetime
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import geopandas as gpd
import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils.functional import cached_property
from shapely.geometry import Point

from counties.common.candidate_lifecycle import apply, recover
from counties.common.import_recovery import ReplayRejected, replay_binding
from counties.common.import_review import captured_binding, review_candidate
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline import (
    HarrisImportPlan,
    HarrisImportRequest,
    HarrisImportResult,
    run_harris_import,
)
from counties.harris.etl_pipeline.completeness import CompletenessReport
from counties.harris.etl_pipeline.tests.test_download_extract_boundaries import _FakeAdapter
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tasks_new import run_etl_pipeline

ACCOUNT = "P100"
#: The fewest homes with which a report is available for any of them.
FOUR_HOMES = (ACCOUNT, "P101", "P102", "P103")
OWNERS = HcadSourceId.REAL_ACCOUNT_OWNER
BUILDINGS = HcadSourceId.REAL_BUILDING_LAND
PARCELS = HcadSourceId.GIS_PARCELS
UNDATED_PARCELS = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(PARCELS).fallback_url

#: The account's market value and living area in each year's files.
VALUES = {2025: 240000, 2026: 250000, 2027: 260000}
AREAS = {2025: 1700, 2026: 1800, 2027: 1900}

#: The parcel's longitude in each year's layer.
PLACES = {2026: -95.437, 2027: -95.122}

#: The longitude of the test's parcel in an older layer, in a newer one, and in a layer that an
#: operator changed by hand.
OLDER, NEWER, CHANGED = -95.437, -95.122, -95.9

BUILDING_RUN = ("etl_pipeline", "run", "--scope", "building-only")
GIS_RUN = ("etl_pipeline", "run", "--scope", "gis-only")
KEPT = "--skip-download"


def buildings_warning(year: int) -> str:
    return (
        f"Real Building Land: the year of this file is not recorded, so it is taken as {year} "
        f"without a check. To use HCAD's file for {year}, run an import that downloads it, "
        "without --skip-download or --skip-extract."
    )


def parcels_warning(year: int) -> str:
    return (
        f"GIS Parcels: the year of this file is not recorded, so it is taken as {year} without a "
        f"check. To use HCAD's file for {year}, run an import that downloads it, without "
        f"--skip-download or --skip-extract. If HCAD has not posted its {year} parcels yet, that "
        "loads its current file, whose year is not confirmed either."
    )


#: What a 2026 import stores first when it uses a building and a parcels file of unrecorded year.
UNRECORDED_2026 = [buildings_warning(2026), parcels_warning(2026)]


class January2027(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2027, 1, 12, 2, tzinfo=tz)


def zipped(members: dict[str, str | bytes]) -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
        for name, content in members.items():
            contents.writestr(name, content)
    return archive.getvalue()


def owners_row(year: int, account: str = ACCOUNT) -> str:
    return f"{account}\t{year}\tA1\t{VALUES[year]}\n"


def owners_text(year: int, account: str = ACCOUNT, *others: str) -> str:
    rows = "".join(owners_row(year, key) for key in (account, *others))
    return f"acct\tyr\tstate_class\ttot_appr_val\n{rows}"


def owners_zip(year: int, *accounts: str) -> bytes:
    return zipped({"real_acct.txt": owners_text(year, *accounts)})


def structural_elements(rows: Iterable[tuple[str, int, str, str]]) -> str:
    """Return a ``structural_elem1.txt`` of (account, building number, type, word) rows."""
    return "acct\tbld_num\tcode\tadj\ttype\ttype_dscr\tcategory_dscr\tdor_cd\n" + "".join(
        f"{account}\t{number}\t4\t0.000000\t{kind}\t\t{word}\tA1\n"
        for account, number, kind, word in rows
    )


def building_texts(
    accounts: Sequence[str],
    *,
    area: int = AREAS[2026],
    bedrooms: int = 3,
    feature: str = "GAR",
    condition: str = "Average",
) -> dict[str, str]:
    """Return the text of each building source file, by name, with one building for each account.

    A new fact that every import reads goes here, because an import warns when no home has it.
    """
    return {
        "building_res.txt": "acct\tbld_num\timpr_tp\tqa_cd\theat_ar\n"
        + "".join(f"{key}\t1\t1001\tC\t{area}\n" for key in accounts),
        "fixtures.txt": "acct\tbld_num\ttype\tunits\n"
        + "".join(
            f"{key}\t1\tRMB\t{bedrooms}\n{key}\t1\tRMF\t2\n{key}\t1\tSTY\t1\n" for key in accounts
        ),
        "extra_features.txt": "acct\tbld_num\tcd\n"
        + "".join(f"{key}\t1\t{feature}\n" for key in accounts),
        "structural_elem1.txt": structural_elements((key, 1, "PCR", condition) for key in accounts),
    }


def building_files(year: int, account: str = ACCOUNT, *others: str) -> dict[str, str]:
    return building_texts((account, *others), area=AREAS[year])


def buildings_zip(year: int, *accounts: str) -> bytes:
    return zipped(building_files(year, *accounts))


def parcels_zip(account: str = ACCOUNT, *others: str) -> bytes:
    accounts = (account, *others)
    with tempfile.TemporaryDirectory() as folder:
        gpd.GeoDataFrame(
            {"ACCT": accounts},
            geometry=[Point(3100000 + place, 13800000) for place in range(len(accounts))],
            crs="EPSG:2278",
        ).to_file(Path(folder) / "ParcelsCity.shp")
        return zipped({path.name: path.read_bytes() for path in sorted(Path(folder).iterdir())})


def other_parcels_zip() -> bytes:
    """The same layer in a zip of its own: a byte-identical zip would be the downloaded file."""
    archive = io.BytesIO(parcels_zip())
    with zipfile.ZipFile(archive, "a") as contents:
        contents.comment = b"another release"
    return archive.getvalue()


def parcel_layer(longitude: float, name: str = "Parcels.shp") -> dict[str, bytes]:
    """Return the files of a layer that holds the test's parcel at ``longitude``."""
    import geopandas as gpd
    from shapely.geometry import Point

    parcels = gpd.GeoDataFrame({"ACCT": ["P100"]}, geometry=[Point(longitude, 29.76)], crs=4326)
    driver = "OpenFileGDB" if name.endswith(".gdb") else "ESRI Shapefile"
    with tempfile.TemporaryDirectory() as folder:
        layer = Path(folder) / name
        layer.parent.mkdir(exist_ok=True)
        parcels.to_crs("EPSG:2278").to_file(layer, driver=driver)
        files = [path for path in Path(folder).rglob("*") if path.is_file()]
        return {str(path.relative_to(folder)): path.read_bytes() for path in files}


class HcadSite:
    """A fake HCAD site for a test case: it serves ``site`` and answers 404 for the rest."""

    def setUp(self):
        super().setUp()
        #: What the site answers for a URL: archive bytes, or an HTTP status.
        self.site: dict[str, bytes | int] = {}
        #: When the site posted the file of a URL. Only for these does it send the size and the
        #: date, by which a download finds that its file is unchanged.
        self.dated: dict[str, datetime] = {}
        #: Called with each URL before the site answers.
        self.during_request: Callable[[str], None] = lambda url: None
        self.requested: list[str] = []
        self.methods: list[str] = []

    def url(self, year: int, source_id: HcadSourceId) -> str:
        return DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).get_url(year)

    @contextmanager
    def serving(self) -> Iterator[None]:
        """Answer every download from ``site`` and record the URLs and methods, in order."""

        def answer(request, *, verify):
            self.during_request(request.url)
            self.requested.append(request.url)
            self.methods.append(request.method)
            posted = self.site.get(request.url, 404)
            if isinstance(posted, int):
                return posted, {}, b""
            headers = {}
            if request.url in self.dated:
                headers = {
                    "Content-Length": str(len(posted)),
                    "Last-Modified": format_datetime(self.dated[request.url], usegmt=True),
                }
            return 200, headers, posted

        def session(_manager):
            offline = requests.Session()
            offline.mount("https://", _FakeAdapter(answer))
            return offline

        module = "counties.harris.etl_pipeline.download"
        with (
            patch(f"{module}.DownloadManager._create_session", session),
            patch(f"{module}.time.sleep"),
        ):
            yield


class DefaultImportYearTestCase(HcadSite, TransactionTestCase):
    #: The homes that are published first and that HCAD's files list.
    accounts: tuple[str, ...] = (ACCOUNT,)

    def setUp(self):
        super().setUp()
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.enterContext(override_settings(**_runtime_settings(root.name)))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ETL_DATA_YEAR", None)
        # The small source files hold none of the optional facts that completeness counts.
        self.enterContext(
            patch(
                "counties.harris.etl_pipeline.orchestrator.check_harris_completeness",
                return_value=CompletenessReport(lines=(), failures=()),
            )
        )
        self.addCleanup(self.drop_candidate_schemas)

    def drop_candidate_schemas(self) -> None:
        with connection.cursor() as cursor:
            for candidate in ImportCandidate.objects.filter(county="harris"):
                cursor.execute(f'DROP SCHEMA IF EXISTS "{candidate.storage_schema}" CASCADE')

    def post_year(self, year: int) -> None:
        """Serve every file HCAD posts for ``year``, and the undated parcels."""
        self.site[self.url(year, OWNERS)] = owners_zip(year, *self.accounts)
        self.site[self.url(year, BUILDINGS)] = buildings_zip(year, *self.accounts)
        self.site[self.url(year, PARCELS)] = parcels_zip(*self.accounts)
        self.site[UNDATED_PARCELS] = parcels_zip(*self.accounts)

    def place(self, name: str, content: bytes) -> None:
        """Put a zip in the download folder by hand."""
        folder = self.root / "downloads"
        folder.mkdir(exist_ok=True)
        (folder / name).write_bytes(content)

    def run_import(self, scope: str, year: int | None = None) -> HarrisImportResult:
        with self.serving():
            return run_harris_import(
                HarrisImportRequest(plan=HarrisImportPlan.from_legacy_scope(scope), data_year=year)
            )

    def publish(self, year: int) -> None:
        """Publish ``year`` through a full import that names it."""
        publish_baseline(self.accounts, value=VALUES[year])
        self.post_year(year)
        self.assertTrue(self.run_import("full", year).wrote_data)
        self.requested.clear()

    def enter_january(self) -> None:
        for module in (
            "counties.harris.etl_pipeline.orchestrator",
            "counties.harris.management.commands.etl_pipeline",
        ):
            self.enterContext(patch(f"{module}.datetime", January2027))

    def run_task(self, task=run_etl_pipeline, **kwargs) -> ImportOperation:
        with self.serving(), patch.object(task, "update_state"):
            task.run(**kwargs)
        return self.last_operation()

    def call(self, *arguments: str) -> list[str]:
        """Run a management command, keep its output lines and return them."""
        output = StringIO()
        try:
            with self.serving():
                call_command(*arguments, stdout=output)
        finally:
            self.lines = output.getvalue().splitlines()
        return self.lines

    @cached_property
    def operator(self):
        return get_user_model().objects.create_superuser("operator", password="test")

    def recover(self, operation: ImportOperation) -> ImportOperation:
        candidate = ImportCandidate.objects.get(operation=operation)
        return recover(
            candidate, user=self.operator, reason="Restore", binding=replay_binding(candidate)
        )

    def last_operation(self) -> ImportOperation:
        operation = ImportOperation.objects.first()
        assert operation is not None
        return operation

    def assert_published(self, operation: ImportOperation, *, year: int, area: int) -> None:
        self.assertEqual((operation.status, operation.requested_year), ("published", year))
        self.assertEqual(operation.candidate.request["data_year"], year)
        self.assertEqual(BuildingDetail.objects.get().heat_area, area)
        self.assertEqual(PropertyRecord.objects.get().value, VALUES[2026])

    def assert_fails_without_advice(self, *errors: str) -> None:
        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        for error in errors:
            self.assertIn(error, str(operation.errors))
        self.assertNotIn("This import is for", str(operation.errors))


class UnrecordedYearTestCase(DefaultImportYearTestCase):
    maxDiff = None

    def place_buildings(self, year: int) -> None:
        self.place("Real_building_land.zip", buildings_zip(year))

    def run_command(self, *arguments: str) -> ImportOperation:
        self.call(*arguments)
        return self.last_operation()

    def year_warnings(self, operation: ImportOperation) -> list[str]:
        return [text for text in operation.warnings if "the year of this file" in text]

    def assert_year_warnings(self, operation: ImportOperation, *expected: str) -> None:
        self.assertEqual(self.year_warnings(operation), list(expected))

    def assert_printed(self, *warnings: str) -> None:
        """The last command printed each warning once, before its last line."""
        for text in warnings:
            self.assertEqual(self.lines.count(f"  - {text}"), 1, self.lines)
            self.assertLess(self.lines.index(f"  - {text}"), len(self.lines) - 1)

    def parcels_unconfirmed(self, operation: ImportOperation) -> bool:
        (file,) = [
            file for file in operation.evidence["validation"]["files"] if file["schema"] == "gis"
        ]
        return file.get("source_year_unconfirmed", False)


class MixedYearTestCase(UnrecordedYearTestCase):
    def post_year(self, year: int) -> None:
        super().post_year(year)
        parcels = zipped(parcel_layer(PLACES[year], "ParcelsCity.shp"))
        self.site[self.url(year, PARCELS)] = self.site[UNDATED_PARCELS] = parcels

    def publish_files(self, *command: str) -> ImportOperation:
        operation = self.run_command(*command)
        self.assertEqual((operation.status, operation.errors), ("published", []))
        return operation

    def publish_without_parcels(self) -> ImportOperation:
        """Publish property values and buildings alone, which takes a review (#360).

        The home has no coordinates afterwards.
        """
        operation = self.run_task(scope="property-and-building")
        self.assertEqual((operation.status, operation.errors), ("awaiting_review", []))
        candidate = operation.candidate
        self.assertEqual(
            candidate.evidence["coverage"]["review_reasons"],
            ["comparable: unexplained loss exceeds 1%"],
        )
        review_candidate(
            candidate,
            user=self.operator,
            reason="Publish without the parcels",
            decision="approved",
            expected_binding=captured_binding(candidate),
        )
        candidate.refresh_from_db()
        self.apply(operation)
        self.assertIsNone(PropertyRecord.objects.get().longitude)
        return operation

    def restore(self, operation: ImportOperation) -> ImportOperation:
        """Recover ``operation``'s publication; its candidate is ready to apply."""
        published = self.published()
        recovery = self.recover(operation)
        self.assertEqual((recovery.status, recovery.errors), ("prepared", []))
        self.assert_year_warnings(recovery)
        self.assertEqual(self.published(), published)
        self.assertEqual(
            {str(recovery.pk) in source["path"] for source in recovery.candidate.sources}, {True}
        )
        return recovery

    def apply(self, recovery: ImportOperation) -> None:
        self.assertEqual(
            apply(recovery.candidate, user=self.operator, reason="Restore").status, "published"
        )

    def edit_records(
        self, operation: ImportOperation, edit: Callable[[dict[str, Any]], None]
    ) -> None:
        """Change what the publication's candidate records about its files."""
        candidate = ImportCandidate.objects.get(operation=operation)
        for record in candidate.sources:
            edit(record)
        candidate.save(update_fields=["sources"])

    def assert_refused(self, operation: ImportOperation, error: str) -> ImportOperation:
        """Recover ``operation``'s publication; it fails with ``error`` alone, changing no row."""
        published = self.published()
        with self.assertRaises(ReplayRejected):
            self.recover(operation)
        recovery = self.last_operation()
        self.assertEqual((recovery.origin, recovery.status), ("admin_recovery", "failed"))
        self.assertEqual(recovery.errors, [error])
        self.assertEqual(self.published(), published)
        return recovery

    def published(self) -> tuple[int, int, int, float]:
        """The published year, and the value, living area and longitude of the one home."""
        home = PropertyRecord.objects.get()
        area = BuildingDetail.objects.get().heat_area
        return published_year(), home.value, area, round(float(home.longitude), 3)

    def imported_as(self, operation: ImportOperation) -> dict[str, set[int]]:
        """The years that the candidate's records give for each source's files."""
        years: dict[str, set[int]] = {}
        for source in operation.candidate.sources:
            years.setdefault(source["source_id"], set()).add(source["requested_year"])
        return years
