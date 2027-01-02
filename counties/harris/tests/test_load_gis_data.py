import errno
import hashlib
import io
import shutil
import tarfile
import tempfile
import warnings
import zipfile
from collections import Counter
from datetime import datetime
from itertools import product
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase, TransactionTestCase, override_settings

from counties.common.import_source_digests import is_source_file
from counties.common.models import ImportOperation
from counties.harris.etl_pipeline import ExtractManager
from counties.harris.etl_pipeline.tests.test_harris_import import _runtime_settings, extracted
from counties.harris.etl_pipeline.tests.test_source_reuse import _counting_hashes
from counties.harris.models import PropertyRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId
from counties.harris.tests.damaged_archives import break_checksum, corrupt_member, encrypt_member
from counties.harris.tests.hcad_imports import (
    CHANGED,
    NEWER,
    OLDER,
    DefaultImportYearTestCase,
    HcadSite,
    parcel_layer,
    zipped,
)


class CentroidCrsTests(TestCase):
    """Parcel centroids must be computed in the shapefile's projected CRS.

    HCAD's Parcels shapefile is projected (US survey feet); taking a centroid
    after reprojecting to EPSG:4326 runs a planar calculation on degrees,
    which geopandas warns about. Mirrors the equivalent Brazos test.
    """

    def _write_polygon_shapefile(self, path: Path):
        import geopandas as gpd
        from shapely.geometry import Polygon

        # An elongated parcel in EPSG:2278 (NAD83 / Texas South Central, ft),
        # the CRS HCAD publishes Parcels.shp in.
        self.parcel = Polygon(
            [(3100000, 13800000), (3101500, 13800000), (3101500, 13800400), (3100000, 13800400)]
        )
        gpd.GeoDataFrame(
            {"ACCT": ["GISCRS001"], "PARCEL_ID": ["P1"]},
            geometry=[self.parcel],
            crs="EPSG:2278",
        ).to_file(path)

    def test_centroid_is_computed_before_reprojection(self):
        import geopandas as gpd

        from counties.harris.etl_pipeline.gis_loader import load_gis_parcels

        PropertyRecord.objects.create(
            address="1 Centroid St",
            city="Houston",
            zipcode="77002",
            account_number="GISCRS001",
            state_class="A1",
            is_residential=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            shp = Path(tmp) / "parcels.shp"
            self._write_polygon_shapefile(shp)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                load_gis_parcels(str(shp), refresh_readiness=False)

            expected = gpd.GeoSeries([self.parcel], crs="EPSG:2278").centroid.to_crs(epsg=4326)

        self.assertEqual(
            [w for w in caught if "geographic CRS" in str(w.message)],
            [],
            "taking a centroid in EPSG:4326 warns; compute it in the projected CRS first",
        )

        record = PropertyRecord.objects.get(account_number="GISCRS001")
        self.assertAlmostEqual(float(record.latitude), float(expected.y.iloc[0]), places=6)
        self.assertAlmostEqual(float(record.longitude), float(expected.x.iloc[0]), places=6)


class LoadGisDataProvenanceTests(TestCase):
    """The command records the parcel URL it downloaded and the year that URL names."""

    def _run(self, downloaded_url: str) -> ImportOperation:
        import geopandas as gpd
        from shapely.geometry import Point

        with tempfile.TemporaryDirectory() as tmp:
            dirname = DEFAULT_HCAD_SOURCE_CATALOG.extract_dirname(HcadSourceId.GIS_PARCELS)
            layer = Path(tmp) / dirname / "parcels.shp"
            layer.parent.mkdir()
            gpd.GeoDataFrame(
                {"ACCT": ["GIS001"]}, geometry=[Point(3100000, 13800000)], crs="EPSG:2278"
            ).to_file(layer)
            downloads = MagicMock()
            downloads.download_file.return_value = MagicMock(
                success=True, local_path=Path(tmp) / "Parcels.zip", source_url=downloaded_url
            )
            extracts = MagicMock()
            extracts.extract_archive.return_value = MagicMock(success=True)
            extracts.get_extract_path.return_value = layer.parent
            module = "counties.harris.management.commands.load_gis_data"
            with (
                override_settings(
                    HCAD_DOWNLOAD_DIR=f"{tmp}/downloads", HCAD_EXTRACT_DIR=f"{tmp}/extracted"
                ),
                patch(f"{module}.DownloadManager", return_value=downloads),
                patch(f"{module}.ExtractManager", return_value=extracts),
                patch(f"{module}.load_gis_parcels", return_value=0),
            ):
                call_command("load_gis_data")
        return ImportOperation.objects.get(intent="gis_coordinates")

    def test_a_yearly_download_records_its_year(self) -> None:
        year = datetime.now().year
        url = f"https://download.hcad.org/data/GIS/Parcels_{year}_Oct.zip"
        operation = self._run(url)

        self.assertEqual({s["source_url"] for s in operation.evidence["sources"]}, {url})
        self.assertEqual({s["source_year"] for s in operation.evidence["sources"]}, {year})
        self.assertNotIn("source_year_unconfirmed", operation.evidence)

    def test_the_current_file_fallback_is_flagged_unconfirmed(self) -> None:
        url = "https://download.hcad.org/data/GIS/Parcels.zip"
        operation = self._run(url)

        self.assertEqual({s["source_url"] for s in operation.evidence["sources"]}, {url})
        self.assertEqual({s["source_year"] for s in operation.evidence["sources"]}, {None})
        self.assertIs(operation.evidence["source_year_unconfirmed"], True)


class LoadGisDataDamagedArchiveTests(TestCase):
    def test_a_damaged_archive_is_a_command_error_that_names_it(self) -> None:
        for damage in (corrupt_member, encrypt_member):
            with (
                self.subTest(damage=damage.__name__),
                tempfile.TemporaryDirectory() as root,
                override_settings(
                    HCAD_DOWNLOAD_DIR=f"{root}/downloads",
                    HCAD_EXTRACT_DIR=f"{root}/extracted",
                    HCAD_LOG_DIR=f"{root}/logs",
                ),
            ):
                archive = Path(root) / "Parcels.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
                    contents.writestr("Parcels.shp", "parcel layer")
                damage(archive, "Parcels.shp")
                (Path(root) / "downloads").mkdir()
                (Path(root) / "extracted").mkdir()

                with (
                    patch(
                        "counties.harris.management.commands.load_gis_data"
                        ".DownloadManager.download_file",
                        return_value=MagicMock(success=True, local_path=archive, source_url=None),
                    ),
                    self.assertRaisesMessage(CommandError, "GIS extraction failed"),
                ):
                    call_command("load_gis_data")

                operation = ImportOperation.objects.first()
                self.assertEqual(operation.status, "failed")
                stored = [*operation.warnings, *operation.errors]
                self.assertTrue(any("Parcels.zip" in text for text in stored), stored)


PARCELS = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(HcadSourceId.GIS_PARCELS)


def file_contents(root: Path) -> dict[Path, bytes]:
    """Return every file under ``root`` with its bytes."""
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


class SkipDownloadTests(HcadSite, TransactionTestCase):
    """The command loads the layer in its ``Parcels.zip`` and records its files (#323, #365, #366).

    Most cases use the zip on disk, with ``--skip-download``.
    """

    def setUp(self):
        super().setUp()
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(**_runtime_settings(root)))
        self.archive = Path(root) / "downloads" / PARCELS.filename
        self.archive.parent.mkdir()
        self.extracted = extracted(root, HcadSourceId.GIS_PARCELS)
        PropertyRecord.objects.create(address="1 A St", account_number="P100", is_residential=True)

    def load(self, *flags: str) -> ImportOperation:
        self.printed = io.StringIO()
        with self.serving():
            call_command("load_gis_data", *flags, stdout=self.printed)
        return ImportOperation.objects.first()

    def post_and_place(self, content: bytes) -> None:
        """Serve ``content`` as this year's parcels, and put the same zip in the download folder."""
        self.site[self.url(datetime.now().year, HcadSourceId.GIS_PARCELS)] = content
        self.archive.write_bytes(content)

    def extract_by_hand(self, members: dict[str, bytes]) -> None:
        """Put a layer's files in the base extract folder, with no record of where they are from."""
        for name, content in members.items():
            path = self.extracted / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def assert_stored(self, longitude: float) -> None:
        self.assertAlmostEqual(float(PropertyRecord.objects.get().longitude), longitude, places=4)

    def put_in_another_folder(self, content: str) -> Path:
        """Write a file in another folder of the base extract root, and return its path."""
        path = self.extracted.with_name("Hearing_files") / "hearings.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def own_copy(self, operation: ImportOperation) -> Path:
        """Return the operation's own copy of the base extract root."""
        return self.extracted.parent / ".imports" / str(operation.pk)

    def test_a_zip_replaced_after_an_import_is_loaded(self):
        self.site[PARCELS.fallback_url] = zipped(parcel_layer(OLDER))
        self.load()
        self.assert_stored(OLDER)
        self.archive.write_bytes(zipped(parcel_layer(NEWER)))

        operation = self.load("--skip-download")

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_zip_beside_files_extracted_before_it_is_loaded_without_an_earlier_import(self):
        self.extract_by_hand(parcel_layer(OLDER))
        self.archive.write_bytes(zipped(parcel_layer(NEWER)))

        operation = self.load("--skip-download")

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_zip_is_loaded_when_nothing_was_extracted(self):
        self.archive.write_bytes(zipped(parcel_layer(NEWER)))

        operation = self.load("--skip-download")

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_zip_that_cannot_be_extracted_keeps_the_stored_coordinates(self):
        self.extract_by_hand(parcel_layer(OLDER))
        self.load("--skip-download")
        self.assert_stored(OLDER)

        for damage in (corrupt_member, encrypt_member, break_checksum):
            with self.subTest(damage=damage.__name__):
                self.archive.write_bytes(zipped(parcel_layer(NEWER)))
                damage(self.archive, "Parcels.dbf")

                with self.assertRaises(CommandError) as raised:
                    self.load("--skip-download")

                self.assert_stored(OLDER)
                operation = ImportOperation.objects.first()
                self.assertEqual(operation.status, "failed")
                used = self.archive.parent / ".imports" / str(operation.pk) / "Parcels.zip"
                self.assertIn(f"Cannot extract {used}: ", str(raised.exception))
                self.assertIn(f"readable copy at {self.archive},", str(raised.exception))

                self.archive.write_bytes(zipped(parcel_layer(NEWER)))
                self.assertEqual(self.load("--skip-download").status, "completed")
                self.assert_stored(NEWER)
                PropertyRecord.objects.update(longitude=OLDER)

    def test_a_url_that_serves_another_format_than_zip_keeps_the_stored_coordinates(self):
        url = "https://example.invalid/Parcels.tar.gz"
        PropertyRecord.objects.update(longitude=OLDER)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as contents:
            for name, content in parcel_layer(NEWER).items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                contents.addfile(member, io.BytesIO(content))
        self.site[url] = archive.getvalue()

        with self.assertRaises(CommandError) as raised:
            self.load("--url", url)

        self.assertEqual(str(raised.exception), "GIS extraction failed: Archive validation failed")
        operation = ImportOperation.objects.first()
        self.assertEqual(operation.status, "failed")
        stored = [*operation.warnings, *operation.errors]
        self.assertIn("Invalid ZIP file Parcels.zip: File is not a zip file", stored)
        self.assert_stored(OLDER)

        # Only the content counts: a zip at the same address loads.
        self.site[url] = zipped(parcel_layer(NEWER))
        self.assertEqual(self.load("--url", url).status, "completed")
        self.assert_stored(NEWER)

    def test_a_layer_added_beside_the_zip_s_own_files_is_not_loaded(self):
        # HCAD's zip holds a geodatabase, and any shapefile is preferred to one.
        layers = (
            ("Parcels.shp", "ParcelsCity.shp"),
            ("Parcels.gdb", "mine.shp"),
            ("Parcels/Parcels.gdb", "Parcels.gdb"),
        )
        for flags, (zipped_layer, added_layer) in product(((), ("--skip-download",)), layers):
            with self.subTest(flags=flags, zipped=zipped_layer, added=added_layer):
                # An earlier case's copy, without an added layer, would supply the extracted files.
                ImportOperation.objects.all().delete()
                shutil.rmtree(self.extracted, ignore_errors=True)
                self.post_and_place(zipped(parcel_layer(NEWER, zipped_layer)))
                call_command("etl_pipeline", "extract", stdout=io.StringIO())
                self.extract_by_hand(parcel_layer(OLDER, added_layer))
                before = file_contents(self.extracted.parent)

                operation = self.load(*flags)

                self.assert_stored(NEWER)
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                own_copy = self.own_copy(operation)
                after = file_contents(self.extracted.parent)
                kept = {path for path in after if not path.is_relative_to(own_copy)}
                self.assertEqual({path: after[path] for path in kept}, before)
                PropertyRecord.objects.update(longitude=None)

    def test_a_zip_kept_by_an_earlier_import_is_loaded_over_a_layer_changed_since(self):
        self.extract_by_hand(parcel_layer(OLDER))
        self.site[PARCELS.fallback_url] = zipped(parcel_layer(NEWER))
        self.load()
        self.assertFalse(self.archive.exists())
        self.extract_by_hand(parcel_layer(CHANGED))

        operation = self.load("--skip-download")

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_the_extracted_files_are_loaded_when_there_is_no_zip(self):
        self.extract_by_hand(parcel_layer(OLDER))

        operation = self.load("--skip-download")

        self.assert_stored(OLDER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_the_extracted_files_are_loaded_after_a_zip_without_a_layer_is_removed(self):
        for members in ({"notes.txt": b"no layer"}, {"Parcels.gpkg": b"not extracted"}):
            with self.subTest(members=list(members)):
                self.extract_by_hand(parcel_layer(OLDER))
                self.archive.write_bytes(zipped(members))
                operation = self.load("--skip-download")
                self.assertEqual(operation.status, "completed_with_warnings")
                self.assertEqual(operation.warnings, ["No GIS shapefile is available"])
                self.assertIsNone(PropertyRecord.objects.get().longitude)
                self.archive.unlink()

                operation = self.load("--skip-download")

                self.assert_stored(OLDER)
                self.assertEqual((operation.status, operation.warnings), ("completed", []))
                PropertyRecord.objects.update(longitude=None)

    def test_a_removed_zip_without_a_layer_leaves_the_layer_an_earlier_import_extracted(self):
        self.site[PARCELS.fallback_url] = zipped(parcel_layer(NEWER))
        self.load()
        # The next import takes this folder from the base root, and the layer from the last copy.
        self.put_in_another_folder("hearings")
        self.archive.write_bytes(zipped({"notes.txt": b"no layer"}))
        operation = self.load("--skip-download")
        used = self.archive.parent / ".imports" / str(operation.pk) / "Parcels.zip"
        self.assertIn(f"No shapefile (.shp) found in {used}", self.printed.getvalue())
        self.archive.unlink()
        PropertyRecord.objects.update(longitude=None)

        operation = self.load("--skip-download")

        self.assert_stored(NEWER)
        self.assertEqual((operation.status, operation.warnings), ("completed", []))

    def test_a_folder_changed_during_the_import_of_a_zip_without_a_layer_reaches_the_next(self):
        other = self.put_in_another_folder("older hearings")
        self.archive.write_bytes(zipped({"notes.txt": b"no layer"}))
        extract_zip = ExtractManager._extract_zip

        def change_other_folder(*args):
            self.put_in_another_folder("newer hearings")
            return extract_zip(*args)

        with patch.object(
            ExtractManager, "_extract_zip", autospec=True, side_effect=change_other_folder
        ):
            self.load("--skip-download")

        operation = self.load("--skip-download")

        copied = self.own_copy(operation) / other.relative_to(self.extracted.parent)
        self.assertEqual(copied.read_text(), "newer hearings")

    def test_a_zip_without_a_layer_leaves_one_warning_of_an_unavailable_copy(self):
        self.extract_by_hand(parcel_layer(OLDER))
        earlier = self.load("--skip-download")
        shutil.rmtree(self.own_copy(earlier))
        self.archive.write_bytes(zipped({"notes.txt": b"no layer"}))

        operation = self.load("--skip-download")

        self.assertEqual(
            operation.warnings,
            [
                f"Retained sources of {earlier.pk} are unavailable; copied the base root",
                "No GIS shapefile is available",
            ],
        )

    def test_a_zip_without_a_layer_never_mixes_the_files_of_two_extractions(self):
        self.extract_by_hand(parcel_layer(OLDER))
        # The next import takes this folder from the last copy, and the layer from the base root.
        self.put_in_another_folder("hearings")
        self.site[PARCELS.fallback_url] = zipped(parcel_layer(NEWER))
        self.load()
        changed = parcel_layer(CHANGED)
        self.extract_by_hand({name: changed[name] for name in ("Parcels.shp", "Parcels.dbf")})
        self.archive.write_bytes(zipped({"notes.txt": b"no layer"}))

        operation = self.load("--skip-download")

        self.assertEqual(operation.warnings, ["No GIS shapefile is available"])
        own_folder = self.own_copy(operation) / self.extracted.name
        own_files = {
            path.name: path.read_bytes()
            for path in own_folder.iterdir()
            # A link would not be a copy: a later change to its target would show through it.
            if is_source_file(path) and not path.is_symlink()
        }
        self.assertEqual(
            own_files, {path.name: path.read_bytes() for path in self.extracted.iterdir()}
        )

    def test_a_zip_without_a_layer_is_a_warning_when_nothing_was_extracted(self):
        self.archive.write_bytes(zipped({"notes.txt": b"no layer"}))

        operation = self.load("--skip-download")

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.warnings, ["No GIS shapefile is available"])

    def test_neither_a_zip_nor_extracted_files_is_a_warning(self):
        operation = self.load("--skip-download")

        self.assertEqual(operation.status, "completed_with_warnings")
        self.assertEqual(operation.warnings, ["No GIS shapefile is available"])

    def test_an_unchanged_zip_is_extracted_only_once(self):
        self.extract_by_hand(parcel_layer(OLDER))
        self.post_and_place(zipped(parcel_layer(NEWER)))
        extract_zip = ExtractManager._extract_zip

        for flags, expected in product(((), ("--skip-download",)), (1, 0)):
            if expected:
                # Without an earlier import, the files extracted by hand are the ones found.
                ImportOperation.objects.all().delete()
            with (
                self.subTest(flags=flags, expected=expected),
                patch.object(
                    ExtractManager, "_extract_zip", autospec=True, side_effect=extract_zip
                ) as extracting,
            ):
                PropertyRecord.objects.update(longitude=None)

                self.assertEqual(self.load(*flags).status, "completed")

                self.assertEqual(extracting.call_count, expected)
                self.assert_stored(NEWER)

    def test_every_file_of_the_loaded_layer_is_recorded_and_no_other(self):
        year = datetime.now().year
        url = self.url(year, HcadSourceId.GIS_PARCELS)
        identities = {
            (): {"source_year": year, "target_year": None, "source_url": url},
            ("--skip-download",): {"source_year": None, "target_year": None, "source_url": None},
        }
        # Each layer, and the zip's other files.
        layers = (
            (parcel_layer(NEWER, "Parcels.gdb"), {}),
            (parcel_layer(NEWER, "Parcels/Parcels.gdb"), {"Parcels/notes.txt": b"notes"}),
            (
                {**parcel_layer(NEWER, "ParcelsCity.shp"), "ParcelsCity.shp.txt": b"metadata"},
                parcel_layer(OLDER, "ParcelsCityOld.shp"),
            ),
            (parcel_layer(NEWER, "Parcels.shp"), {}),
            (parcel_layer(NEWER, "Parcels[1].shp"), {}),
        )
        for flags, (layer, others) in product(identities, layers):
            with self.subTest(flags=flags, layer=min(layer)):
                self.post_and_place(zipped({**others, **layer}))

                operation = self.load(*flags)

                self.assert_stored(NEWER)
                folder = self.own_copy(operation) / self.extracted.name
                self.assertEqual(
                    operation.evidence["sources"],
                    [
                        {
                            "path": str(folder / name),
                            "sha256": hashlib.sha256(content).hexdigest(),
                            **identities[flags],
                        }
                        for name, content in sorted(layer.items())
                        if not name.endswith(".cpg")  # never extracted
                    ],
                )

    def test_each_recorded_file_is_digested_once(self):
        for name in ("Parcels.shp", "Parcels.gdb"):
            with self.subTest(layer=name):
                ImportOperation.objects.all().delete()
                self.site[PARCELS.fallback_url] = zipped(parcel_layer(NEWER, name))
                hashed, counting = _counting_hashes()

                with counting:
                    operation = self.load()

                downloaded = self.archive.parent / ".imports" / str(operation.pk) / PARCELS.filename
                recorded = [Path(source["path"]) for source in operation.evidence["sources"]]
                self.assertEqual(hashed, Counter([downloaded, *recorded]))

    def test_a_full_disk_is_named_and_the_same_zip_loads_afterwards(self):
        self.archive.write_bytes(zipped(parcel_layer(NEWER)))
        full = OSError(errno.ENOSPC, "No space left on device")

        with (
            patch.object(ExtractManager, "_extract_zip", side_effect=full),
            self.assertRaisesMessage(CommandError, "No space left on device"),
        ):
            self.load("--skip-download")

        self.assertEqual(ImportOperation.objects.first().status, "failed")
        self.assertIsNone(PropertyRecord.objects.get().longitude)
        self.load("--skip-download")
        self.assert_stored(NEWER)

    def test_a_damaged_zip_is_reported_with_the_good_one_a_failed_import_downloaded(self):
        self.archive.write_bytes(zipped(parcel_layer(OLDER)))
        corrupt_member(self.archive, "Parcels.dbf")
        unloadable = {
            name: content
            for name, content in parcel_layer(NEWER).items()
            if not name.endswith(".prj")
        }
        self.site[PARCELS.fallback_url] = zipped(unloadable)
        with self.assertRaisesMessage(ValueError, "coordinate reference system is missing"):
            self.load()
        downloaded = self.archive.parent / ".imports" / str(ImportOperation.objects.first().pk)

        with self.assertRaisesMessage(CommandError, "Cannot extract"):
            self.load("--skip-download")

        warnings_stored = ImportOperation.objects.first().warnings
        self.assertTrue(any(str(downloaded) in text for text in warnings_stored), warnings_stored)


class GisImportTests(DefaultImportYearTestCase):
    def test_an_added_layer_with_a_bracket_in_its_name_is_refused(self):
        self.publish(2026)
        published = PropertyRecord.objects.get().longitude
        parcels = zipped(parcel_layer(NEWER, "Parcels.gdb"))
        self.site[self.url(2026, HcadSourceId.GIS_PARCELS)] = parcels
        self.place(PARCELS.filename, parcels)
        self.call("etl_pipeline", "extract")
        for name, content in parcel_layer(CHANGED, "mine[1].shp").items():
            (extracted(self.root, HcadSourceId.GIS_PARCELS) / name).write_bytes(content)

        with self.assertRaises(CommandError):
            self.call("etl_pipeline", "run", "--scope", "gis-only", "--year", "2026")

        operation = self.last_operation()
        self.assertEqual(operation.status, "failed")
        self.assertIn(
            "mine[1].shp: extracted content does not match the retained archive",
            str(operation.errors),
        )
        self.assertEqual(PropertyRecord.objects.get().longitude, published)
