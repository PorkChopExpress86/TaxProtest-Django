"""Read a map layer from a copy on the container's own disk, with only the columns that are needed.

Under Docker Desktop the counties' files lie in a folder shared from Windows. The library reads a
layer in many small pieces, which there can take several times as long as from a copy (#720).
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

# No county's logger: what that one logs is stored as a warning of the import.
logger = logging.getLogger(__name__)

_IN_PLACE = "Reading %s in place, without a temporary copy: %s"


class _Copies:
    """The copies made in one block, in a temporary folder that is created with the first."""

    def __init__(self) -> None:
        self._folder: tempfile.TemporaryDirectory[str] | None = None
        self._places: dict[Path, Path] = {}

    def place(self, layer: Path, files: Sequence[Path]) -> Path:
        """Where to read ``layer``: its copy, made at the first call, or itself without room."""
        if layer not in self._places:
            if self._folder is None:
                try:
                    self._folder = tempfile.TemporaryDirectory(
                        prefix="map-layer-", ignore_cleanup_errors=True
                    )
                except OSError as exc:
                    logger.warning(_IN_PLACE, layer, exc)
                    self._places[layer] = layer
                    return layer
            target = Path(self._folder.name) / str(len(self._places))
            self._places[layer] = copy_layer(layer, files, target)
        return self._places[layer]

    def remove(self) -> None:
        if self._folder is not None:
            self._folder.cleanup()


_COPIES: ContextVar[_Copies | None] = ContextVar("map_layer_copies", default=None)


@contextmanager
def copied_once() -> Iterator[None]:
    """Copy each layer that is read inside the block once, and remove the copies as it ends."""
    copies = _Copies()
    token = _COPIES.set(copies)
    try:
        yield
    finally:
        _COPIES.reset(token)
        copies.remove()


def copy_layer(layer: Path, files: Sequence[Path], target: Path) -> Path:
    """Copy the files of ``layer`` into the new folder ``target``, and give the layer's copy.

    When they cannot be copied, as on a full disk, it gives ``layer`` itself and says so in the log.
    """
    try:
        needed = sum(path.stat().st_size for path in files)
        free = shutil.disk_usage(target.parent).free
        if free < needed:
            raise OSError(f"it needs {needed:,} bytes and {free:,} are free")
        for path in files:
            copy = target / path.relative_to(layer.parent)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, copy)
    except OSError as exc:
        shutil.rmtree(target, ignore_errors=True)
        logger.warning(_IN_PLACE, layer, exc)
        return layer
    return target / layer.name


def read_map_layer(
    layer: Path, files: Sequence[Path], choose: Callable[[list[str]], Collection[str]]
) -> Any:
    """Read the shapes of ``layer`` and the columns that ``choose`` picks from the file's names.

    ``files`` are all files of the layer: a folder's, or those that share a shapefile's name. Inside
    ``copied_once`` every reading uses one copy. Elsewhere the copy goes when the reading ends.
    """
    copies = _COPIES.get()
    if copies is None:
        with copied_once():
            return read_map_layer(layer, files, choose)
    place = copies.place(layer, files)
    if place != layer:
        try:
            return _read(place, choose)
        except Exception as exc:
            # A refusal is stored with the library's text, which has to name the retained file.
            logger.info("Reading %s again in place, because its copy failed: %s", layer, exc)
    return _read(layer, choose)


def _read(path: Path, choose: Callable[[list[str]], Collection[str]]) -> Any:
    import geopandas as gpd
    import pyogrio

    names = [str(name) for name in pyogrio.read_info(path)["fields"]]
    return gpd.read_file(path, columns=list(choose(names)))
