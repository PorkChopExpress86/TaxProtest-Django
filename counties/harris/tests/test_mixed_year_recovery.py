"""A recovery restores a Harris dataset whose files were imported as different years (#355).

Cases run the real commands and tasks against a fake HCAD site with the clock at January 2027, then
recover and apply through the Candidate lifecycle. Unless a class says otherwise, 2026 was published
first through a real full import. Values, living areas and the parcel's place differ between years,
so a published row names the file it came from.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import geopandas as gpd
from shapely.geometry import Point

from counties.common.candidate_lifecycle import apply
from counties.common.import_recovery import ReplayRejected
from counties.common.import_review import captured_binding, review_candidate
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.etl_pipeline.candidate import source_roots
from counties.harris.etl_pipeline.tests.test_harris_import import extracted
from counties.harris.etl_pipeline.tests.test_import_publication import publish_baseline
from counties.harris.models import BuildingDetail, ExtraFeature, PropertyRecord
from counties.harris.readiness import published_year
from counties.harris.tests.test_default_import_year import (
    ACCOUNT,
    AREAS,
    BUILDINGS,
    OWNERS,
    PARCELS,
    UNDATED_PARCELS,
    VALUES,
    building_files,
    buildings_zip,
    owners_zip,
    zipped,
)
from counties.harris.tests.test_load_gis_data import parcel_layer
from counties.harris.tests.test_unrecorded_source_year import (
    BUILDING_RUN,
    GIS_RUN,
    KEPT,
    UnrecordedYearTestCase,
)

#: The parcel's longitude in each year's layer.
PLACES = {2026: -95.437, 2027: -95.122}


def no_single_year(name: str) -> str:
    return f"Retained Harris records do not give one year for the files of {name}"


def no_import(name: str) -> str:
    return f"Retained Harris records do not say which import loaded each file of {name}"


def dated_buildings(year: int) -> bytes:
    """A building zip whose rows say that they are of ``year``."""
    files = building_files(year)
    for name in ("building_res.txt", "extra_features.txt"):
        header, row = files[name].splitlines()
        files[name] = f"{header}\tyr\n{row}\t{year}\n"
    return zipped(files)


def dated_parcels(year: int) -> bytes:
    """A parcel layer whose rows say that they are of ``year``."""
    with tempfile.TemporaryDirectory() as folder:
        gpd.GeoDataFrame(
            {"ACCT": [ACCOUNT], "TAX_YEAR": [year]},
            geometry=[Point(3100000, 13800000)],
            crs="EPSG:2278",
        ).to_file(Path(folder) / "ParcelsCity.shp")
        return zipped({path.name: path.read_bytes() for path in sorted(Path(folder).iterdir())})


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


class MixedYearRecoveryTests(MixedYearTestCase):
    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()
        self.post_year(2027)

    def test_buildings_of_another_year_come_back_beside_the_values(self):
        first = self.publish_files(*BUILDING_RUN, "--year", "2027")
        self.publish_files(*BUILDING_RUN, "--year", "2026")

        recovery = self.restore(first)

        self.assertEqual(recovery.candidate.property_source_year, 2026)
        self.assertEqual(
            (recovery.requested_year, recovery.candidate.request["data_year"]), (2027, 2027)
        )
        self.assertEqual(
            self.imported_as(recovery), {OWNERS: {2026}, BUILDINGS: {2027}, PARCELS: {2026}}
        )
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2026], PLACES[2026]))

        self.apply(recovery)

        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2027], PLACES[2026]))

        self.requested.clear()
        self.publish_files(*BUILDING_RUN)

        self.assertEqual(set(self.requested), {self.url(2026, BUILDINGS)})
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2026], PLACES[2026]))

    def test_parcels_of_another_year_come_back_beside_the_values(self):
        first = self.publish_files(*GIS_RUN, "--year", "2027")
        self.publish_files(*GIS_RUN, "--year", "2026")

        recovery = self.restore(first)

        self.assertEqual(recovery.candidate.property_source_year, 2026)
        self.assertEqual(
            self.imported_as(recovery), {OWNERS: {2026}, BUILDINGS: {2026}, PARCELS: {2027}}
        )
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2026], PLACES[2026]))

        self.apply(recovery)

        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2026], PLACES[2027]))

    def test_a_restored_dataset_can_be_restored_again(self):
        first = self.publish_files(*BUILDING_RUN, "--year", "2027")
        self.publish_files(*BUILDING_RUN, "--year", "2026")
        restored = self.restore(first)
        self.apply(restored)
        self.publish_files(*BUILDING_RUN, "--year", "2026")

        again = self.restore(restored)

        self.assertEqual(self.imported_as(again), self.imported_as(restored))
        self.apply(again)
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2027], PLACES[2026]))

    def test_an_import_of_another_stage_keeps_the_year_of_the_buildings(self):
        self.publish_files(*BUILDING_RUN, "--year", "2027")
        # More than one, so that the buildings' records are older than the import before it.
        for _ in range(2):
            last = self.publish_files(*GIS_RUN)
        self.assertEqual(last.requested_year, 2026)
        self.publish_files(*BUILDING_RUN, "--year", "2026")

        recovery = self.restore(last)

        self.assertEqual(
            self.imported_as(recovery), {OWNERS: {2026}, BUILDINGS: {2027}, PARCELS: {2026}}
        )
        self.apply(recovery)
        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2027], PLACES[2026]))

    def test_a_year_in_the_building_rows_is_checked_as_the_buildings_year(self):
        for year in (2026, 2027):
            self.site[self.url(year, BUILDINGS)] = dated_buildings(year)
        first = self.publish_files(*BUILDING_RUN, "--year", "2027")
        self.publish_files(*BUILDING_RUN, "--year", "2026")

        self.apply(self.restore(first))

        self.assertEqual(self.published(), (2026, VALUES[2026], AREAS[2027], PLACES[2026]))

    def recover_a_publication_without_parcels(self) -> ImportOperation:
        """Its home has no coordinates, so the recovery, which has them, needs a review too."""
        publication = self.publish_without_parcels()
        self.assertEqual(publication.requested_year, 2027)

        recovery = self.recover(publication)

        self.assertEqual((recovery.status, recovery.errors), ("awaiting_review", []))
        self.assert_year_warnings(recovery)
        self.assertEqual(
            self.imported_as(recovery), {OWNERS: {2027}, BUILDINGS: {2027}, PARCELS: {2026}}
        )
        return recovery

    def test_kept_parcels_of_another_year_are_not_refused(self):
        self.assertFalse(self.parcels_unconfirmed(self.recover_a_publication_without_parcels()))

    def test_kept_undated_parcels_keep_their_mark(self):
        del self.site[self.url(2026, PARCELS)]
        self.publish_files(*GIS_RUN)

        self.assertTrue(self.parcels_unconfirmed(self.recover_a_publication_without_parcels()))


class UnchangedRecoveryTests(MixedYearTestCase):
    """What a recovery did before it checked each source against a year of its own."""

    def test_a_recovery_of_one_year_stores_the_evidence_of_its_publication(self):
        self.publish(2026)
        publication = self.last_operation()

        recovery = self.restore(publication)

        self.assertEqual(self.stored(recovery), self.stored(publication))

    def stored(self, operation: ImportOperation) -> dict[str, Any]:
        evidence = {
            key: operation.evidence[key] for key in ("sources", "acquired_sources", "validation")
        }
        self.assertEqual(operation.candidate.sources, evidence["sources"])
        return json.loads(json.dumps(evidence).replace(str(operation.pk), "{operation}"))

    def test_an_appended_file_that_was_replaced_since_still_refuses_the_recovery(self):
        self.publish(2026)
        older = self.last_operation().candidate
        # What an earlier release stored for a file that added rows to the published ones.
        older.request["property_file"] = {
            "path": str(self.root / "appended.txt"),
            "append": True,
            "limit": None,
            "batch_size": 5000,
        }
        older.save(update_fields=["request"])
        with patch.dict(os.environ, {"ETL_DATA_YEAR": "2026"}):
            publication = self.publish_without_parcels()
        self.assertNotIn("property_file", publication.candidate.request)

        with self.assertRaisesMessage(ReplayRejected, "unavailable for append or limited"):
            self.recover(publication)


class OlderFileTests(MixedYearTestCase):
    """A candidate still lists the files of a source that its own import replaced.

    Only the replaced ones hold the feature ``POOL``, which the newer files have as ``GAR``.
    """

    FULL_RUN = ("etl_pipeline", "run", "--year", "2026")
    DETAIL = "extra_features_detail1.txt"

    def setUp(self):
        super().setUp()
        publish_baseline()
        self.enter_january()

    def older_buildings(self) -> bytes:
        detail = "acct\tbld_num\tcd\nP100\t1\tPOOL\n"
        return zipped({**building_files(2026), self.DETAIL: detail})

    def feature(self) -> str:
        return ExtraFeature.objects.get().feature_code

    def test_buildings_without_a_file_that_the_older_zip_holds(self):
        for year in (2026, 2027):
            with self.subTest(year=year):
                self.post_year(2026)
                self.site[self.url(2026, BUILDINGS)] = self.older_buildings()
                self.publish_files(*self.FULL_RUN)
                self.assertEqual(self.feature(), "POOL")
                self.site[self.url(year, BUILDINGS)] = buildings_zip(year)
                newer = self.publish_files(*BUILDING_RUN, "--year", str(year))
                self.site[self.url(2026, BUILDINGS)] = self.older_buildings()
                self.publish_files(*BUILDING_RUN, "--year", "2026")
                self.assertEqual(self.feature(), "POOL")

                self.apply(self.restore(newer))

                self.assertEqual(self.feature(), "GAR")
                self.assertEqual(self.published()[2], AREAS[year])

    def test_a_geodatabase_without_a_file_that_the_older_zip_holds(self):
        older = zipped(
            {**parcel_layer(PLACES[2026], "Parcels.gdb"), "Parcels.gdb/a0000000f.gdbtable": b"old"}
        )
        newer = zipped(parcel_layer(PLACES[2027], "Parcels.gdb"))
        for year in (2026, 2027):
            with self.subTest(year=year):
                self.post_year(2026)
                self.site[self.url(2026, PARCELS)] = older
                self.publish_files(*self.FULL_RUN)
                self.site[self.url(year, PARCELS)] = newer
                first = self.publish_files(*GIS_RUN, "--year", str(year))
                self.site[self.url(2026, PARCELS)] = older
                self.publish_files(*GIS_RUN, "--year", "2026")
                self.assertEqual(self.published()[3], PLACES[2026])

                self.apply(self.restore(first))

                self.assertEqual(self.published()[3], PLACES[2027])

    def test_extracted_files_come_back_without_the_zip_of_the_older_import(self):
        self.place("Real_acct_owner.zip", owners_zip(2026))
        self.place("Real_building_land.zip", self.older_buildings())
        self.place("Parcels.zip", zipped(parcel_layer(PLACES[2026], "ParcelsCity.shp")))
        self.publish_files(*self.FULL_RUN, KEPT)
        (self.root / "downloads" / "Real_building_land.zip").unlink()
        # The same files less one, so that the older zip would confirm those that were loaded.
        folder = extracted(self.root, BUILDINGS)
        folder.mkdir(parents=True)
        for name, text in building_files(2026).items():
            (folder / name).write_text(text)
        newer = self.publish_files(*BUILDING_RUN, KEPT, "--skip-extract")
        self.assertEqual(self.feature(), "GAR")

        recovery = self.restore(newer)

        self.apply(recovery)
        self.assertEqual(self.feature(), "GAR")
        self.assertEqual(
            set(recovery.evidence["acquired_sources"]), {"Real_acct_owner.zip", "Parcels.zip"}
        )
        self.assertEqual(
            {Path(source["path"]).name for source in recovery.candidate.sources}
            & {"Real_building_land.zip", self.DETAIL},
            set(),
        )


class RefusedYearTests(MixedYearTestCase):
    """A file that is not of the year its record says it was imported as is refused.

    The year that each refusal calls requested is the record's, not the one the publication's own
    import asked for.
    """

    def setUp(self):
        super().setUp()
        self.publish(2026)
        self.enter_january()

    def change_year(self, operation: ImportOperation, source_id: str, year: int) -> None:
        """Record the source's files as imported and, where that is recorded, as of ``year``."""

        def edit(record):
            if record["source_id"] == source_id:
                record["requested_year"] = year
                if record["source_year"] is not None:
                    record["source_year"] = year

        self.edit_records(operation, edit)

    def test_property_rows_of_another_year(self):
        publication = self.last_operation()
        self.change_year(publication, OWNERS, 2027)

        self.assert_refused(
            publication, "real_acct.txt:2: source year 2026 differs from requested 2027"
        )

    def test_building_rows_of_another_year(self):
        self.site[self.url(2026, BUILDINGS)] = dated_buildings(2026)
        publication = self.publish_files(*BUILDING_RUN)
        self.change_year(publication, BUILDINGS, 2027)

        self.assert_refused(
            publication,
            "building_res.txt:2: source year 2026 differs from requested 2027; "
            "extra_features.txt:2: source year 2026 differs from requested 2027",
        )

    def test_a_parcel_layer_of_another_year(self):
        self.site[self.url(2026, PARCELS)] = dated_parcels(2026)
        publication = self.publish_files(*GIS_RUN)
        self.change_year(publication, PARCELS, 2027)

        self.assert_refused(
            publication,
            "ParcelsCity.shp: unusable requested GIS: GIS source year 2026 differs from "
            "requested 2027",
        )

    def test_a_download_of_another_year(self):
        self.post_year(2027)
        self.publish_files(*BUILDING_RUN, "--year", "2027")
        publication = self.last_operation()

        def edit(record):
            if record["requested_year"] == 2027:
                record["requested_year"] = 2026

        self.edit_records(publication, edit)

        self.assert_refused(
            publication,
            "Real Building Land: acquired source year 2027 differs from requested 2026",
        )


class UnusableRecordTests(MixedYearTestCase):
    """Records that do not say what to copy, or as which year, are refused before any copy."""

    def setUp(self):
        super().setUp()
        self.post_year(2026)
        # Undated parcels, so that no recorded year is left to disagree with the changed one.
        del self.site[self.url(2026, PARCELS)]
        detail = "acct\tbld_num\tcd\nP100\t1\t"
        details = {f"extra_features_detail{n}.txt": f"{detail}F{n}\n" for n in (1, 2)}
        self.site[self.url(2026, BUILDINGS)] = zipped({**building_files(2026), **details})
        publish_baseline()
        self.assertTrue(self.run_import("full", 2026).wrote_data)
        self.enter_january()
        self.full = self.last_operation()

    def assert_refused_before_any_copy(self, operation: ImportOperation, error: str) -> None:
        recovery = self.assert_refused(operation, error)
        self.assertFalse(ImportCandidate.objects.filter(operation=recovery).exists())
        folders = [root / ".imports" / str(recovery.pk) for root in source_roots()]
        self.assertEqual([folder.is_dir() for folder in folders], [True, True])
        self.assertEqual([path for folder in folders for path in folder.iterdir()], [])

    def test_a_year_that_is_no_whole_number(self):
        missing = object()
        for year in (missing, None, "2026", 2026.0, True, False):
            with self.subTest(year=year):

                def edit(record, year=year):
                    if record["source_id"] == PARCELS:
                        record["requested_year"] = year
                        if year is missing:
                            del record["requested_year"]

                self.edit_records(self.full, edit)

                self.assert_refused_before_any_copy(self.full, no_single_year("GIS Parcels"))

    def test_files_of_one_import_with_different_years(self):
        def edit(record):
            if record["path"].endswith("Real_building_land.zip"):
                record["requested_year"] = record["source_year"] = 2027

        self.edit_records(self.full, edit)

        self.assert_refused_before_any_copy(self.full, no_single_year("Real Building Land"))

    def test_a_file_whose_record_names_another_import(self):
        for name, source, owner in (
            ("extra_features_detail2.txt", "Real Building Land", "nonsense"),
            ("extra_features_detail2.txt", "Real Building Land", "Real_building_land"),
            ("extra_features_detail2.txt", "Real Building Land", 7),
            ("real_acct.txt", "Real Account Owner", "nonsense"),
        ):
            with self.subTest(name=name, owner=owner):

                def edit(record, name=name, owner=owner):
                    record.pop("source_operation_id", None)
                    if record["path"].endswith(name):
                        record["source_operation_id"] = owner

                self.edit_records(self.full, edit)

                self.assert_refused_before_any_copy(self.full, no_import(source))

    def test_an_inherited_file_that_no_longer_names_its_import(self):
        publication = self.publish_files(*GIS_RUN)

        def edit(record):
            if record["path"].endswith("extra_features_detail2.txt"):
                record["source_operation_id"] = None

        self.edit_records(publication, edit)

        self.assert_refused_before_any_copy(publication, no_import("Real Building Land"))
