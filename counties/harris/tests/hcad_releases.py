"""Whole releases of HCAD's files for import tests, told apart by every value they hold.

Each release shares no file with another, so the published rows and the recorded zips name the
release that an import loaded. ``hcad_imports`` has what these build on, and the rules for files.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from counties.common.models import ImportOperation
from counties.harris.etl_pipeline.candidate import source_roots
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG
from counties.harris.tests.hcad_imports import (
    ACCOUNT,
    BUILDINGS,
    KEPT,
    OWNERS,
    PARCELS,
    UNDATED_PARCELS,
    MixedYearTestCase,
    parcel_layer,
    structural_elements,
    zipped,
)

FULL_RUN = ("etl_pipeline", "run")


@dataclass(frozen=True)
class Release:
    """One version of HCAD's files. ``number`` tells its values and bytes from any other's."""

    number: int
    year: int = 2026
    #: Whether the building zip has one more file of features than other releases have.
    detailed: bool = False

    @property
    def rows(self) -> tuple[int, int, str, float]:
        """The value, living area, feature and longitude of the one home."""
        number = self.number
        return 200000 + number, 1500 + number, f"F{number}", round(-95.4 - number / 100, 3)

    @property
    def condition(self) -> str:
        return ("Unsound", "Excellent", "Good", "Fair", "Poor")[self.number % 5]

    @cached_property
    def members(self) -> dict[str, dict[str, bytes]]:
        value, area, feature, longitude = self.rows
        features = f"acct\tbld_num\tcd\n{ACCOUNT}\t1\t"
        buildings = {
            "building_res.txt": f"acct\tbld_num\timpr_tp\theat_ar\n{ACCOUNT}\t1\t1001\t{area}\n",
            "fixtures.txt": "acct\tbld_num\ttype\tunits\n"
            f"{ACCOUNT}\t1\tRMB\t{self.number}\n{ACCOUNT}\t1\tRMF\t2\n{ACCOUNT}\t1\tSTY\t1\n",
            "extra_features.txt": f"{features}{feature}\n",
            "structural_elem1.txt": structural_elements([(ACCOUNT, 1, "PCR", self.condition)]),
        }
        if self.detailed:
            buildings["extra_features_detail1.txt"] = f"{features}D{self.number}\n"
        owners = f"acct\tyr\tstate_class\ttot_appr_val\n{ACCOUNT}\t{self.year}\tA1\t{value}\n"
        # With more line ends in each release, as some files of two layers are the same.
        parcels = {
            name: content + b"\n" * self.number
            for name, content in parcel_layer(longitude, "ParcelsCity.shp").items()
        }
        return {
            OWNERS: {"real_acct.txt": owners.encode()},
            BUILDINGS: {name: text.encode() for name, text in buildings.items()},
            PARCELS: parcels,
        }

    @cached_property
    def zips(self) -> dict[str, bytes]:
        return {source: zipped(members) for source, members in self.members.items()}


FIRST, SECOND, THIRD = Release(1), Release(2), Release(3)
OLDER = Release(4)


def filename(source_id: str) -> str:
    return DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class RecoveredFilesTestCase(MixedYearTestCase):
    def setUp(self):
        super().setUp()
        publish_baseline()
        self.enter_january()

    def post(self, release: Release) -> None:
        """Serve the release's files as HCAD's files for its year."""
        for source_id, content in release.zips.items():
            self.site[self.url(release.year, source_id)] = content
        self.site[UNDATED_PARCELS] = release.zips[PARCELS]

    def place_zips(self, release: Release) -> None:
        """Put the release's zips in the download folder by hand."""
        for source_id, content in release.zips.items():
            self.place(filename(source_id), content)

    def publish_release(self, release: Release, *flags: str) -> ImportOperation:
        self.post(release)
        operation = self.publish_files(*FULL_RUN, "--year", str(release.year), *flags)
        self.assertEqual(self.rows(), release.rows)
        return operation

    def restore_and_apply(self, operation: ImportOperation) -> ImportOperation:
        recovery = self.restore(operation)
        self.apply(recovery)
        return recovery

    def rows(self) -> tuple[int, int, str, float]:
        home = PropertyRecord.objects.get()
        return (
            home.value,
            BuildingDetail.objects.get().heat_area,
            ExtraFeature.objects.get().feature_code,
            round(float(home.longitude), 3),
        )

    def assert_loads(
        self,
        release: Release,
        *command: str,
        sources: tuple[str, ...] = (BUILDINGS,),
        warnings: tuple[str, ...] = (),
        dated: bool = True,
    ) -> ImportOperation:
        """Run an import. It publishes the release's own ``sources``, with exactly ``warnings``."""
        operation = self.run_command(*command)
        self.assertEqual((operation.status, operation.errors), ("published", []))
        self.assertEqual(
            {
                item["source_id"]: item["sha256"]
                for item in operation.candidate.sources
                if item["path"].endswith(".zip") and "source_operation_id" not in item
            },
            {source_id: sha256(release.zips[source_id]) for source_id in sources},
        )
        self.assertEqual(self.file_warnings(operation), list(warnings))
        recorded = operation.evidence.get("acquired_sources", {})
        self.assertEqual(
            {name: entry["source_year"] for name, entry in recorded.items()},
            {filename(source_id): release.year for source_id in sources} if dated else {},
        )
        self.assertEqual(self.rows(), release.rows)
        return operation

    def file_warnings(self, operation: ImportOperation) -> list[str]:
        """Every warning but the two that these imports give whatever file they load."""
        others = ("No 2026 assessment history", "No 2025 assessment history", " source not found ")
        return [text for text in operation.warnings if not any(other in text for other in others)]

    def assert_stores_coordinates(self, release: Release) -> None:
        """``load_gis_data --skip-download`` stores the release's coordinates, from its layer."""
        PropertyRecord.objects.update(longitude=-90)
        operation = self.run_command("load_gis_data", KEPT)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))
        (loaded,) = [
            item["sha256"]
            for item in operation.evidence["sources"]
            if item["path"].endswith(".shp")
        ]
        self.assertEqual(loaded, sha256(release.members[PARCELS]["ParcelsCity.shp"]))
        self.assertEqual(self.rows()[3], release.rows[3])

    def copies(self, operation: ImportOperation) -> list[Path]:
        """The operation's own copies of the download folder and of the extracted files."""
        return [root / ".imports" / str(operation.pk) for root in source_roots()]
