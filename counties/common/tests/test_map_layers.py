"""A map layer is read from one temporary copy, with only the columns asked for (#720)."""

import errno
import shutil
import tempfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
from django.test import SimpleTestCase
from shapely.geometry import Point

from counties.common.map_layers import copied_once, read_map_layer
from counties.common.tests.layer_reads import watched_layer_reads

LOGGER = "counties.common.map_layers"
Usage = namedtuple("Usage", "total used free")


class MapLayerTests(SimpleTestCase):
    def setUp(self):
        self.retained = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layer = self.write("Parcels[1].shp", "ESRI Shapefile")
        self.reads = self.enterContext(watched_layer_reads())

    def write(self, name: str, driver: str) -> Path:
        path = self.retained / name
        path.parent.mkdir(exist_ok=True)
        gpd.GeoDataFrame(
            {"owner": ["A", "B"], "year": [2026, 2027], "ID": [1, 2]},
            geometry=[Point(1, 2), Point(3, 4)],
            crs=2278,
        ).to_file(path, driver=driver)
        return path

    def read(self, layer: Path | None = None, *names: str) -> gpd.GeoDataFrame:
        layer = layer or self.layer
        files = layer.iterdir() if layer.is_dir() else layer.parent.glob("Parcels[[]1]*")
        return read_map_layer(layer, sorted(files), lambda _: names or ("ID",))

    def test_it_reads_a_copy_with_only_the_chosen_columns(self):
        for layer in (self.layer, self.write("Parcels.gdb", "OpenFileGDB")):
            with self.subTest(layer.name):
                self.reads.layers.clear()
                offered = []

                def choose(names, offered=offered):
                    offered.append(names)
                    return ["ID", "owner"]

                files = layer.iterdir() if layer.is_dir() else layer.parent.glob("*.*")
                frame = read_map_layer(layer, [path for path in files if path.is_file()], choose)

                self.assertEqual(offered, [["owner", "year", "ID"]])
                self.assertEqual(list(frame.columns), ["owner", "ID", "geometry"])
                self.assertEqual(list(frame["ID"]), [1, 2])
                self.assertEqual(frame.crs.to_epsg(), 2278)
                self.assertEqual([path.name for path in self.reads.copies()], [layer.name])
                self.assertEqual(self.reads.left(), [])

    def test_all_readings_in_a_block_share_one_copy_that_goes_with_the_block(self):
        for ending in (None, ValueError("failed"), KeyboardInterrupt()):
            with self.subTest(type(ending).__name__):
                self.reads.layers.clear()
                try:
                    with copied_once():
                        self.read()
                        (copy,) = self.reads.copies()
                        written = copy.stat().st_ino
                        self.read(None, "owner")
                        self.assertEqual(copy.stat().st_ino, written)
                        self.assertNotEqual(self.reads.left(), [])
                        if ending is not None:
                            raise ending
                except type(ending) as raised:
                    self.assertIs(raised, ending)
                self.assertEqual(len(self.reads.layers), 2)
                self.assertEqual(self.reads.copies(), {copy})
                self.assertEqual(self.reads.left(), [])

    def test_two_layers_of_one_name_have_a_copy_each(self):
        other = self.retained / "other"
        other.mkdir()
        for path in self.retained.glob("Parcels[[]1]*"):
            shutil.copy(path, other)
        with copied_once():
            self.read()
            self.read(other / self.layer.name)
            self.assertEqual(len(self.reads.copies()), 2)
        self.assertEqual(self.reads.left(), [])

    def test_an_interrupted_copy_leaves_nothing(self):
        def interrupt(source, target):
            Path(target).write_bytes(b"part")
            raise KeyboardInterrupt

        with (
            patch("shutil.copyfile", interrupt),
            self.assertRaises(KeyboardInterrupt),
            copied_once(),
        ):
            self.read()
        self.assertEqual(self.reads.left(), [])

    def assert_reads_the_retained_file(self) -> None:
        with self.assertLogs(LOGGER, "WARNING") as logged, copied_once():
            self.assertEqual(list(self.read()["ID"]), [1, 2])
            self.assertEqual([path for path in self.reads.folder.rglob("*") if path.is_file()], [])
            self.read()
        self.assertEqual([path for path, _ in self.reads.layers], [self.layer, self.layer])
        (message,) = logged.output
        self.assertIn(str(self.layer), message)
        self.assertEqual(self.reads.left(), [])

    def test_without_room_for_the_copy_it_reads_the_retained_file_and_says_so(self):
        size = sum(path.stat().st_size for path in self.retained.glob("Parcels[[]1]*"))
        with patch("shutil.disk_usage", return_value=Usage(10**9, 0, size - 1)):
            self.assert_reads_the_retained_file()
        self.reads.layers.clear()
        with patch("shutil.disk_usage", return_value=Usage(10**9, 0, size)), copied_once():
            self.read()
        self.assertEqual(len(self.reads.copies()), 1)

    def test_without_a_folder_for_the_copy_it_reads_the_retained_file_and_says_so(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch("tempfile.mkdtemp", side_effect=full):
            self.assert_reads_the_retained_file()

    def test_a_disk_that_fills_during_the_copy_counts_as_no_room(self):
        def fill(source, target):
            Path(target).write_bytes(b"part")
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch("shutil.copyfile", fill):
            self.assert_reads_the_retained_file()

    def test_an_unreadable_layer_is_refused_with_the_name_of_the_retained_file(self):
        self.layer.write_bytes(b"no shapes")
        with self.assertRaises(Exception) as raised:
            self.read()
        self.assertIn(str(self.layer), str(raised.exception))
        self.assertNotIn(str(self.reads.folder), str(raised.exception))
