"""Watch which files an import reads a map layer from."""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import geopandas as gpd


@dataclass
class LayerReads:
    """The layers that were read, and the folder that their copies belong in."""

    folder: Path
    #: The path of each layer read, and the names of the columns that came back.
    layers: list[tuple[Path, list[str]]] = field(default_factory=list)

    def copies(self) -> set[Path]:
        """The layers read from a copy."""
        return {path for path, _ in self.layers if path.is_relative_to(self.folder)}

    def left(self) -> list[Path]:
        """What the folder holds. It goes with the block of ``watched_layer_reads``."""
        return list(self.folder.iterdir())


@contextmanager
def watched_layer_reads() -> Iterator[LayerReads]:
    """Give the process an empty temporary folder, and record each layer that it reads."""
    read_file = gpd.read_file
    with tempfile.TemporaryDirectory() as folder:
        reads = LayerReads(Path(folder))

        def watched(path: Any, *args: Any, **kwargs: Any) -> Any:
            frame = read_file(path, *args, **kwargs)
            reads.layers.append((Path(path), [str(name) for name in frame.columns]))
            return frame

        with patch("tempfile.tempdir", folder), patch("geopandas.read_file", watched):
            yield reads
